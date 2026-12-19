"""
Screener.in scraper for quarterly financials.

Why: Yahoo's `quarterly_income_stmt` typically returns only 4-5 quarters and
has stale / missing rows for many NSE names. Screener.in publishes 12-20
quarters of Revenue, Net Profit and EPS in a clean HTML table. More history
= dramatically better trend estimation, seasonal decomposition, and
prediction-interval calibration.

Contract:
    fetch_quarterly(symbol) -> list[dict] | None
        Each dict: {quarter_end (iso), revenue_cr, net_profit_cr, eps}
        Sorted newest -> oldest. Returns None on any failure (caller falls
        back to Yahoo).

Cached to disk for 6 hours; Screener page-loads are heavy so cache aggressively.
Fail-open everywhere.
"""
from __future__ import annotations

import json
import time
from io import StringIO
from pathlib import Path
from threading import Lock

import pandas as pd
import requests

# Ensures requests sessions default to verify=False under corporate proxies.
try:
    import ssl_patch  # noqa: F401
except Exception:
    pass

import config
import json_store

_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "screener_quarterly.json"
_CACHE_FILE.parent.mkdir(exist_ok=True)

# Separate cache for the lightweight "top ratios" block (P/E, ROE, ROCE, ...).
_RATIOS_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "screener_ratios.json"

_TTL_HOURS = 6
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# ------------------------------------------------------------------- cache
# Process-wide, lock-guarded, throttled-flush cache. The previous
# implementation re-read the entire JSON on every symbol hit and re-wrote it
# on every miss with no lock, which under 24 workers created heavy I/O and
# occasional file-corruption on concurrent writes.
_QUARTERLY_LOCK = Lock()
_QUARTERLY_MEM: dict | None = None
_QUARTERLY_DIRTY = False

_RATIOS_LOCK = Lock()
_RATIOS_MEM: dict | None = None
_RATIOS_DIRTY = False

_FLUSH_INTERVAL_SEC = 30.0
_LAST_FLUSH_TS = {"quarterly": 0.0, "ratios": 0.0}


def _load_cache() -> dict:
    global _QUARTERLY_MEM
    with _QUARTERLY_LOCK:
        if _QUARTERLY_MEM is not None:
            return _QUARTERLY_MEM
        if _CACHE_FILE.exists():
            try:
                _QUARTERLY_MEM = json.loads(_CACHE_FILE.read_text()) or {}
            except Exception:
                _QUARTERLY_MEM = {}
        else:
            _QUARTERLY_MEM = {}
        return _QUARTERLY_MEM


def _save_cache(data: dict | None = None, *, force: bool = False) -> None:
    global _QUARTERLY_DIRTY
    # NOTE: _load_cache() acquires _QUARTERLY_LOCK internally; call it BEFORE
    # the outer lock block to avoid a same-thread deadlock.
    if data is not None and data is not _QUARTERLY_MEM:
        _load_cache().update(data)
        _QUARTERLY_DIRTY = True
    with _QUARTERLY_LOCK:
        if not _QUARTERLY_DIRTY:
            return
        now = time.time()
        if not force and (now - _LAST_FLUSH_TS["quarterly"]) < _FLUSH_INTERVAL_SEC:
            return
        try:
            json_store.write_json(_CACHE_FILE, _QUARTERLY_MEM or {})
            _QUARTERLY_DIRTY = False
            _LAST_FLUSH_TS["quarterly"] = now
        except Exception:
            pass


def _fresh(row: dict) -> bool:
    return (time.time() - float(row.get("ts", 0) or 0)) < _TTL_HOURS * 3600


# --------------------------------------------------------------- parsing
def _num(v) -> float | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s or s in ("-", "—", "NA", "N/A"):
        return None
    # Screener uses "1,234.56" and sometimes "1,234.56%" or "-12.3"
    s = s.replace(",", "").replace("%", "").replace("\u2013", "-").replace("\u2014", "-")
    try:
        return float(s)
    except Exception:
        return None


def _parse_month_col(c) -> str | None:
    """Convert 'Jun 2024' -> '2024-06-30' (quarter end)."""
    s = str(c).strip()
    try:
        d = pd.Timestamp(s + "-01") + pd.offsets.MonthEnd(0)
        return d.date().isoformat()
    except Exception:
        return None


def _norm_label(s) -> str:
    """Normalize a Screener row label: strip whitespace/nbsp/`+` expander marker."""
    return (str(s).replace("\xa0", " ").replace("+", "").strip().lower())


def _find_row(df: pd.DataFrame, label_col, candidates: list[str]) -> pd.Series | None:
    labels = df[label_col].map(_norm_label)
    wanted = [c.lower() for c in candidates]
    # Exact match first.
    for name in wanted:
        m = labels == name
        if m.any():
            return df.loc[m].iloc[0]
    # Contains match as fallback.
    for name in wanted:
        m = labels.str.contains(name, na=False, regex=False)
        if m.any():
            return df.loc[m].iloc[0]
    return None


def _extract_from_table(df: pd.DataFrame) -> list[dict] | None:
    """Return quarters list from a candidate Screener quarterly table, or None."""
    if df is None or df.empty or df.shape[1] < 3:
        return None

    label_col = df.columns[0]
    labels = df[label_col].map(_norm_label)

    # Must look like Screener's quarters table.
    if not ((labels == "sales").any() or (labels == "revenue").any()):
        return None

    sales_row = _find_row(df, label_col, ["Sales", "Revenue"])
    np_row = _find_row(df, label_col, ["Net Profit", "Profit after tax", "PAT"])
    eps_row = _find_row(df, label_col, ["EPS in Rs", "EPS", "EPS (Rs)"])

    quarters: list[dict] = []
    for c in df.columns[1:]:
        qe = _parse_month_col(c)
        if not qe:
            continue
        rec: dict = {"quarter_end": qe}
        if sales_row is not None:
            rec["revenue_cr"] = _num(sales_row.get(c))
        if np_row is not None:
            rec["net_profit_cr"] = _num(np_row.get(c))
        if eps_row is not None:
            rec["eps"] = _num(eps_row.get(c))
        quarters.append(rec)

    if not quarters:
        return None
    quarters.sort(key=lambda q: q["quarter_end"], reverse=True)
    return quarters


# A single Session per process gives us keep-alive + cookie persistence, which
# dramatically reduces Screener's rate-limit hits and TLS renegotiations under
# corporate proxies.
_SESSION_LOCK = Lock()
_SESSION: requests.Session | None = None
_SESSION_PRIMED = False


def _get_session() -> requests.Session:
    global _SESSION, _SESSION_PRIMED
    with _SESSION_LOCK:
        if _SESSION is None:
            _SESSION = requests.Session()
            _SESSION.headers.update(_HEADERS)
        if not _SESSION_PRIMED:
            try:
                # Prime cookies + TLS session by hitting the homepage first.
                _SESSION.get("https://www.screener.in/", timeout=6, verify=False)
                _SESSION_PRIMED = True
            except Exception:
                # Non-fatal -- next call will retry.
                pass
        return _SESSION


def _fetch_html(url: str, retries: int = 0) -> str | None:
    """
    Fetch HTML with a short per-URL timeout so a slow / blocked network
    doesn't stall the worker pool. Timeout was 8s with 1 retry (up to 16s
    per URL, 32s per symbol on the 2-URL company-page attempt). Now 4s with
    no retry -- combined with the per-scan circuit breaker in
    results_calendar that trips after 2 consecutive misses, this bounds
    Screener's worst-case cost per symbol to ~8s (2 URLs) and per scan to
    just a few missed symbols before it's disabled for the rest of the run.
    """
    session = _get_session()
    for attempt in range(retries + 1):
        try:
            r = session.get(url, timeout=4, verify=False)
            if r.status_code == 200 and r.text and len(r.text) > 5000:
                return r.text
        except Exception:
            pass
        if attempt < retries:
            time.sleep(0.3 * (attempt + 1))

    # Fallback: curl_cffi (bundled with yfinance) impersonates a real Chrome
    # TLS handshake, which often gets through corporate proxies that terminate
    # `requests`'s plain-TLS sessions to third-party hosts. One attempt only --
    # this path is the slowest, and a bulk scan cannot afford many of these.
    try:
        from curl_cffi import requests as _ccr  # type: ignore
        r = _ccr.get(url, impersonate="chrome124", timeout=6, verify=False)
        if getattr(r, "status_code", 0) == 200 and getattr(r, "text", None) and len(r.text) > 5000:
            return r.text
    except Exception:
        pass

    return None


def probe(timeout: float = 4.0) -> bool:
    """
    Cheap one-shot reachability check for screener.in. Used before a bulk scan
    so that, if Screener is blocked/unreachable on this network, every worker
    can skip it immediately instead of each burning ~tens of seconds on
    per-symbol timeouts. Returns True if the homepage responds 200.

    Deliberately uses a bare short-timeout request (NOT the shared primed
    session) so the probe itself is strictly bounded to ~timeout seconds.
    """
    try:
        r = requests.get("https://www.screener.in/", timeout=timeout,
                         verify=False, headers=_HEADERS)
        if getattr(r, "status_code", 0) == 200:
            return True
    except Exception:
        pass
    # curl_cffi second chance (corporate-proxy friendly).
    try:
        from curl_cffi import requests as _ccr  # type: ignore
        r = _ccr.get("https://www.screener.in/", impersonate="chrome124",
                     timeout=timeout, verify=False)
        return getattr(r, "status_code", 0) == 200
    except Exception:
        return False


# --- Reachability short-circuit -------------------------------------------
# If a probe fails, subsequent fetch_* calls in the same process should NOT
# each burn their own ~8s timeouts. Cache the last probe result for a short
# window; a big scan then costs at most one timeout instead of hundreds.
_REACHABILITY_LOCK = Lock()
_REACHABILITY_TTL_SEC = 120.0
_REACHABILITY_STATE = {"ts": 0.0, "ok": True}


def _reachable() -> bool:
    """Cached wrapper around probe() to gate bulk-scan network calls."""
    with _REACHABILITY_LOCK:
        now = time.time()
        age = now - _REACHABILITY_STATE["ts"]
        if age < _REACHABILITY_TTL_SEC:
            return bool(_REACHABILITY_STATE["ok"])
        ok = probe(timeout=4.0)
        _REACHABILITY_STATE["ts"] = now
        _REACHABILITY_STATE["ok"] = ok
        return ok


def _read_tables(html: str) -> list[pd.DataFrame]:
    """Parse HTML tables, trying lxml first then bs4 for robustness."""
    for flavor in ("lxml", "bs4"):
        try:
            return pd.read_html(StringIO(html), flavor=flavor)
        except Exception:
            continue
    return []


# ----------------------------------------------------------------- public
def fetch_quarterly(symbol: str, use_cache: bool = True) -> list[dict] | None:
    """
    Return list of quarterly rows for NSE `symbol`, newest-first, or None.

    Tries `/consolidated/` first (preferred for group companies) then falls
    back to `/`. Successful results cached on disk for `_TTL_HOURS`; failures
    are NOT cached so the next scan retries.
    """
    if not symbol:
        return None
    sym = symbol.strip().upper()

    if use_cache:
        cache = _load_cache()
        row = cache.get(sym)
        if row and _fresh(row) and row.get("quarters"):
            return row.get("quarters")

    # If Screener is unreachable right now, don't burn per-symbol HTTP
    # timeouts (~8s each) across the whole worker pool. Cached result is
    # already valid for _REACHABILITY_TTL_SEC.
    if not _reachable():
        return None

    quarters = None
    for path in ("consolidated/", ""):
        url = f"https://www.screener.in/company/{sym}/{path}"
        html = _fetch_html(url)
        if not html:
            continue
        tables = _read_tables(html)
        for df in tables:
            try:
                q = _extract_from_table(df)
            except Exception:
                q = None
            if q and len(q) >= 4:
                quarters = q
                break
        if quarters:
            basis = "consolidated" if path else "standalone"
            for rec in quarters:
                rec["basis"] = basis
            break

    # Only cache successes -- otherwise a transient 429 would poison the cache
    # for `_TTL_HOURS`.
    if quarters:
        global _QUARTERLY_DIRTY
        # NOTE: _load_cache() acquires _QUARTERLY_LOCK internally (threading.Lock
        # is NOT re-entrant), so it MUST be called BEFORE the outer lock block to
        # avoid a same-thread deadlock.
        cache = _load_cache()
        with _QUARTERLY_LOCK:
            cache[sym] = {"ts": time.time(), "quarters": quarters}
            _QUARTERLY_DIRTY = True
        _save_cache()  # throttled flush
    return quarters


# ------------------------------------------------------- top ratios (P/E, ROE...)
def _load_ratios_cache() -> dict:
    global _RATIOS_MEM
    with _RATIOS_LOCK:
        if _RATIOS_MEM is not None:
            return _RATIOS_MEM
        if _RATIOS_CACHE_FILE.exists():
            try:
                _RATIOS_MEM = json.loads(_RATIOS_CACHE_FILE.read_text()) or {}
            except Exception:
                _RATIOS_MEM = {}
        else:
            _RATIOS_MEM = {}
        return _RATIOS_MEM


def _save_ratios_cache(data: dict | None = None, *, force: bool = False) -> None:
    global _RATIOS_DIRTY
    # NOTE: _load_ratios_cache() acquires _RATIOS_LOCK internally; call it
    # BEFORE the outer lock block to avoid a same-thread deadlock.
    if data is not None and data is not _RATIOS_MEM:
        _load_ratios_cache().update(data)
        _RATIOS_DIRTY = True
    with _RATIOS_LOCK:
        if not _RATIOS_DIRTY:
            return
        now = time.time()
        if not force and (now - _LAST_FLUSH_TS["ratios"]) < _FLUSH_INTERVAL_SEC:
            return
        try:
            json_store.write_json(_RATIOS_CACHE_FILE, _RATIOS_MEM or {})
            _RATIOS_DIRTY = False
            _LAST_FLUSH_TS["ratios"] = now
        except Exception:
            pass


# Maps the normalized Screener label -> (output_key, is_percent).
# `+` in the label is stripped by _norm_label so e.g. "roce %" -> "roce".
_RATIO_LABELS = {
    "market cap": ("market_cap_cr", False),
    "current price": ("current_price", False),
    "stock p/e": ("stock_pe", False),
    "price to earning": ("stock_pe", False),
    "book value": ("book_value", False),
    "dividend yield": ("dividend_yield_pct", True),
    "roce": ("roce_pct", True),
    "roe": ("roe_pct", True),
    "face value": ("face_value", False),
}


def _parse_top_ratios(html: str) -> dict | None:
    """Parse Screener's `#top-ratios` block into a flat dict of numeric ratios.

    Returns keys like market_cap_cr, stock_pe, roe_pct, roce_pct,
    dividend_yield_pct, book_value, face_value, current_price, high_52w,
    low_52w. Missing entries are simply absent. Fail-open -> None on error.
    """
    try:
        from bs4 import BeautifulSoup  # bundled via pandas.read_html(flavor="bs4")
    except Exception:
        return None

    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            return None

    ul = soup.find(id="top-ratios")
    if ul is None:
        return None

    out: dict = {}
    for li in ul.find_all("li"):
        name_el = li.find(class_="name")
        if not name_el:
            continue
        label = _norm_label(name_el.get_text())
        numbers = [_num(n.get_text()) for n in li.find_all(class_="number")]
        numbers = [n for n in numbers if n is not None]
        if not numbers:
            continue

        # "High / Low" carries two numbers -> 52-week band.
        if label.startswith("high") and "low" in label:
            out["high_52w"] = numbers[0]
            if len(numbers) > 1:
                out["low_52w"] = numbers[1]
            continue

        for key, (out_key, _is_pct) in _RATIO_LABELS.items():
            if label.startswith(key):
                out[out_key] = numbers[0]
                break

    return out or None


def fetch_ratios(symbol: str, use_cache: bool = True) -> dict | None:
    """Return Screener's top-ratios dict for NSE `symbol`, or None.

    Lightweight companion to `fetch_quarterly`: pulls the headline ratios block
    (Stock P/E, ROE, ROCE, Market Cap, Dividend Yield, 52w High/Low, ...).
    Cached on disk for `_TTL_HOURS`; only successes are cached. Fail-open.
    """
    if not symbol:
        return None
    sym = symbol.strip().upper()

    if use_cache:
        cache = _load_ratios_cache()
        row = cache.get(sym)
        if row and _fresh(row) and row.get("ratios"):
            return row.get("ratios")

    if not _reachable():
        return None

    ratios = None
    for path in ("consolidated/", ""):
        url = f"https://www.screener.in/company/{sym}/{path}"
        html = _fetch_html(url)
        if not html:
            continue
        try:
            ratios = _parse_top_ratios(html)
        except Exception:
            ratios = None
        if ratios:
            break

    if ratios:
        global _RATIOS_DIRTY
        # NOTE: _load_ratios_cache() acquires _RATIOS_LOCK internally (threading.Lock
        # is NOT re-entrant), so it MUST be called BEFORE the outer lock block to
        # avoid a same-thread deadlock.
        cache = _load_ratios_cache()
        with _RATIOS_LOCK:
            cache[sym] = {"ts": time.time(), "ratios": ratios}
            _RATIOS_DIRTY = True
        _save_ratios_cache()  # throttled flush
    return ratios


# ------------------------------------------------- shareholding pattern
# Quarterly Promoter / FII / DII / Public holding % from Screener's
# #shareholding table. Same fail-open contract as the other fetchers.
_SHP_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "screener_shareholding.json"
_SHP_LOCK = Lock()
_SHP_MEM: dict | None = None


def _shp_load() -> dict:
    global _SHP_MEM
    with _SHP_LOCK:
        if _SHP_MEM is None:
            try:
                _SHP_MEM = json.loads(_SHP_CACHE_FILE.read_text()) if _SHP_CACHE_FILE.exists() else {}
            except Exception:
                _SHP_MEM = {}
        return _SHP_MEM


def _parse_shareholding(html: str) -> dict | None:
    """Return {"quarters": [...oldest->newest], "rows": {label: [values]}} or None."""
    try:
        from bs4 import BeautifulSoup
    except Exception:
        return None
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    sec = soup.find(id="shareholding")
    table = sec.find("table") if sec is not None else None
    if table is None:
        return None

    header = [th.get_text(strip=True) for th in table.find_all("th")]
    quarters = header[1:] if header and header[0] == "" else header
    rows: dict[str, list] = {}
    for tr in table.find_all("tr"):
        cells = tr.find_all(["td", "th"])
        if len(cells) < 2:
            continue
        label = _norm_label(cells[0].get_text(" ", strip=True))
        vals = [_num(c.get_text(strip=True)) for c in cells[1:]]
        if label and any(v is not None for v in vals):
            rows[label] = vals
    if not rows or not quarters:
        return None
    # Screener lists quarters newest-first; flip to oldest-first for trends.
    quarters = list(reversed(quarters))
    rows = {k: list(reversed(v)) for k, v in rows.items()}
    return {"quarters": quarters, "rows": rows}


def fetch_shareholding(symbol: str, use_cache: bool = True) -> dict | None:
    """Quarterly shareholding pattern for NSE `symbol`, or None. Fail-open."""
    if not symbol:
        return None
    sym = symbol.strip().upper()

    cache = _shp_load()
    row = cache.get(sym)
    ttl_sec = float(getattr(config, "SHAREHOLDING_CACHE_TTL_DAYS", 7)) * 86400
    if (use_cache and row and row.get("data")
            and (time.time() - float(row.get("ts", 0) or 0)) < ttl_sec):
        return row["data"]

    if not _reachable():
        return None

    data = None
    for path in ("consolidated/", ""):
        html = _fetch_html(f"https://www.screener.in/company/{sym}/{path}")
        if not html:
            continue
        try:
            data = _parse_shareholding(html)
        except Exception:
            data = None
        if data:
            break

    if data:
        with _SHP_LOCK:
            cache[sym] = {"ts": time.time(), "data": data}
        try:
            json_store.write_json(_SHP_CACHE_FILE, cache)
        except Exception:
            pass
    return data


