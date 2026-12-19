"""MoneyControl quarterly-financials client via unauth JSON API.

Uses api.moneycontrol.com/mcapi/v1/stock/estimates/hits-misses which returns
10 quarters of actual Revenue + EPS per NSE symbol. Playwright was tried
first but MC.com/financials/* is Akamai-protected; the api.* subdomain is
not. See git history for the Playwright attempt.

Contract: mirrors screener_client.fetch_quarterly.
    fetch_quarterly(symbol) -> [{quarter_end, revenue_cr, net_profit_cr, eps,
                             basis, eps_beat, rev_beat}, ...]
                               newest-first, or None on failure.
"""
from __future__ import annotations
import json, re, time, threading
from pathlib import Path
import pandas as pd, requests
try:
    import ssl_patch  # noqa: F401
except Exception:
    pass
import config
import json_store

_CACHE_DIR = Path(__file__).parent / config.CACHE_DIR
_CACHE_DIR.mkdir(exist_ok=True)
_QUARTERLY_CACHE_FILE = _CACHE_DIR / "moneycontrol_quarterly.json"
_CODES_CACHE_FILE     = _CACHE_DIR / "moneycontrol_symbol_codes.json"
_TTL_HOURS = 12

_BREAKER_LOCK      = threading.Lock()
_BREAKER_FAILS     = 0
_BREAKER_DISABLED  = False
# Trip after 3 transport-level failures (was 6). At ~4s timeout each that's
# ~12s of wasted worker-pool time before MC is disabled for the rest of the
# scan and workers fall through to Yahoo instead of stacking timeouts.
_BREAKER_MAX_FAILS = 3
_SESSION_LOCK = threading.Lock()
_SESSION: requests.Session | None = None

_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_HEADERS_JSON = {"User-Agent": _USER_AGENT,
                 "Accept": "application/json, text/plain, */*",
                 "Accept-Language": "en-IN,en;q=0.9",
                 "Referer": "https://www.moneycontrol.com/",
                 "Origin": "https://www.moneycontrol.com"}
_HEADERS_HTML = {"User-Agent": _USER_AGENT,
                 "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                 "Accept-Language": "en-IN,en;q=0.9",
                 "Referer": "https://www.moneycontrol.com/"}


def _load_json(path):
    if not path.exists(): return {}
    try:    return json.loads(path.read_text(encoding="utf-8"))
    except Exception: return {}

def _save_json(path, data):
    try:    json_store.write_json(path, data)
    except Exception: pass

_QUARTERLY_SCHEMA = 2  # bump when the per-quarter row shape changes

def _fresh(row):
    return (time.time() - float(row.get("ts", 0) or 0)) < _TTL_HOURS * 3600

def _reset_breaker():
    global _BREAKER_FAILS, _BREAKER_DISABLED
    with _BREAKER_LOCK:
        _BREAKER_FAILS = 0
        _BREAKER_DISABLED = False

def _breaker_ok():
    with _BREAKER_LOCK:
        return not _BREAKER_DISABLED

def _record(success):
    global _BREAKER_FAILS, _BREAKER_DISABLED
    with _BREAKER_LOCK:
        if success:
            _BREAKER_FAILS = 0
        else:
            _BREAKER_FAILS += 1
            if _BREAKER_FAILS >= _BREAKER_MAX_FAILS:
                _BREAKER_DISABLED = True

def _get_session():
    global _SESSION
    with _SESSION_LOCK:
        if _SESSION is None:
            s = requests.Session()
            s.headers.update({"User-Agent": _USER_AGENT})
            _SESSION = s
        return _SESSION

def _http_get_json(url, retries=0):
    """
    GET JSON from the api.moneycontrol.com endpoint. Breaker health is recorded
    HERE: a server response (any HTTP status) means the network is fine, while a
    transport exception (timeout / connection reset) is a real failure. This
    prevents per-symbol "no data" misses from tripping the breaker and disabling
    MoneyControl for the whole scan.

    Timeout tightened to 4s (was 8s) and default retries dropped to 0 so a
    hung / blocked network can't sit 133 workers on 8+8=16s of timeouts each
    before the breaker fires. Combined with _BREAKER_MAX_FAILS=3, worst-case
    dead-network cost per scan is ~12s of stall then everything skips MC.
    """
    s = _get_session()
    for attempt in range(retries + 1):
        try:
            r = s.get(url, headers=_HEADERS_JSON, timeout=4, verify=False)
            _record(True)  # server responded -> network is healthy
            if r.status_code == 200 and r.text:
                try:    return r.json()
                except Exception: return None
            if r.status_code in (429, 503):
                if attempt < retries:
                    time.sleep(0.6 * (attempt + 1)); continue
                return None
            return None
        except Exception:
            _record(False)  # transport-level failure
            if attempt < retries:
                time.sleep(0.3 * (attempt + 1))
    return None

def _http_get_text(url, retries=0):
    """
    GET text from www.moneycontrol.com (autosuggest symbol resolver only). This
    subdomain is sometimes Akamai-blocked even when api.* works, so its failures
    are treated as per-symbol resolution misses and do NOT touch the breaker.
    """
    s = _get_session()
    for attempt in range(retries + 1):
        try:
            r = s.get(url, headers=_HEADERS_HTML, timeout=4, verify=False)
            if r.status_code == 200 and r.text:
                return r.text
        except Exception:
            pass
        if attempt < retries:
            time.sleep(0.3 * (attempt + 1))
    return None


def probe(timeout: float = 3.0) -> bool:
    """
    One-shot reachability check for the MoneyControl API. Called at the start
    of a Results-tab scan so a network that blocks MC can disable it up front
    rather than every one of ~130 workers each paying a per-symbol timeout
    before the circuit breaker fires.

    Important: some networks time out on the bare root
    `https://api.moneycontrol.com/` while the real JSON endpoint used by this
    module is still reachable. Probe both, and succeed if either responds with
    a non-5xx status.
    """
    urls = [
        "https://api.moneycontrol.com/",
        (
            "https://api.moneycontrol.com/mcapi/v1/stock/estimates/hits-misses"
            "?deviceType=W&scId=RI&ex=N&type=eps&financialType=C"
        ),
    ]
    for url in urls:
        try:
            r = requests.get(
                url,
                headers={"User-Agent": _USER_AGENT},
                timeout=float(timeout), verify=False,
            )
            if int(getattr(r, "status_code", 0) or 0) < 500:
                return True
        except Exception:
            continue
    return False


def reset_for_scan() -> None:
    """Re-enable MoneyControl for a new Results scan after any prior breaker trip."""
    _reset_breaker()

def _num(v):
    if v is None: return None
    if isinstance(v, (int, float)):
        try:
            if v != v: return None
            return float(v)
        except Exception: return None
    s = str(v).strip()
    if not s or s in ("-", "--", "\u2014", "\u2013", "NA", "N/A", "NM"):
        return None
    s = s.replace(",", "").replace("\u00a0", "").replace("%", "")
    s = s.replace("\u2013", "-").replace("\u2014", "-")
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:    return float(s)
    except Exception: return None

_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec"])}

def _quarter_to_isodate(q):
    if not q: return None
    s = str(q).strip().lower()
    parts = re.split(r"[\s'\-/]+", s)
    if len(parts) < 2: return None
    mon = _MONTHS.get(parts[0][:3])
    if mon is None: return None
    try:    yr = int(parts[1])
    except Exception: return None
    if yr < 100: yr += 2000
    try:
        d = pd.Timestamp(year=yr, month=mon, day=1) + pd.offsets.MonthEnd(0)
        return d.date().isoformat()
    except Exception: return None

_AUTOSUGGEST_URL = ("https://www.moneycontrol.com/mccode/common/autosuggestion_solr.php"
                    "?query={q}&type=1&format=json&callback=suggest1")

def _resolve_mc_code(nse_symbol):
    if not nse_symbol: return None
    sym = nse_symbol.strip().upper()
    cache = _load_json(_CODES_CACHE_FILE)
    row = cache.get(sym)
    if isinstance(row, dict) and row.get("code"):
        return row["code"]
    text = _http_get_text(_AUTOSUGGEST_URL.format(q=sym))
    if not text: return None
    m = re.search(r"\((.*)\)\s*;?\s*$", text, re.DOTALL)
    if not m: return None
    try:    arr = json.loads(m.group(1))
    except Exception: return None
    if not isinstance(arr, list): return None
    for entry in arr:
        if not isinstance(entry, dict): continue
        code = str(entry.get("sc_id") or entry.get("sc_sectindcode") or "").strip()
        if code:
            cache[sym] = {"code": code}
            _save_json(_CODES_CACHE_FILE, cache)
            return code
    return None

_HITS_MISSES_URL = ("https://api.moneycontrol.com/mcapi/v1/stock/estimates/hits-misses"
                    "?deviceType=W&scId={code}&ex={ex}&type={typ}&financialType={ft}")

def _fetch_hits_misses(mc_code, typ, ex="N", financial_type="C"):
    url = _HITS_MISSES_URL.format(code=mc_code, ex=ex, typ=typ, ft=financial_type)
    j = _http_get_json(url)
    if not j or not isinstance(j, dict): return None
    if j.get("success") not in (1, "1", True): return None
    lst = ((j.get("data") or {}).get("list")) or []
    if not isinstance(lst, list): return None
    return lst

def _beat_type(t):
    """MC 'positive'/'inline'/'negative' -> 'beat'/'inline'/'miss' (else None)."""
    return {"positive": "beat", "inline": "inline", "negative": "miss"}.get(
        str(t or "").strip().lower())

def _fetch_quarterly_raw(mc_code, bases=("C", "S")):
    for ft in bases:
        eps_rows = _fetch_hits_misses(mc_code, "eps", financial_type=ft) or []
        rev_rows = _fetch_hits_misses(mc_code, "revenue", financial_type=ft) or []
        if not eps_rows and not rev_rows: continue
        eps_by_q, rev_by_q = {}, {}
        # "type" is MC's beat/inline/miss call vs the analyst consensus.
        eps_beat, rev_beat = {}, {}
        for row in eps_rows:
            q = str(row.get("quarter") or "").strip()
            if q:
                eps_by_q[q] = _num(row.get("actual"))
                eps_beat[q] = _beat_type(row.get("type"))
        for row in rev_rows:
            q = str(row.get("quarter") or "").strip()
            if q:
                rev_by_q[q] = _num(row.get("actual"))
                rev_beat[q] = _beat_type(row.get("type"))
        seen, ordered = set(), []
        for src in (rev_rows, eps_rows):
            for row in src:
                q = str(row.get("quarter") or "").strip()
                if q and q not in seen:
                    seen.add(q); ordered.append(q)
        out = []
        for q in ordered:
            iso = _quarter_to_isodate(q)
            if not iso: continue
            out.append({"quarter_end": iso,
                        "revenue_cr": rev_by_q.get(q),
                        "net_profit_cr": None,
                        "eps": eps_by_q.get(q),
                        "basis": "consolidated" if ft == "C" else "standalone",
                        "eps_beat": eps_beat.get(q),
                        "rev_beat": rev_beat.get(q)})
        out = [r for r in out if r["revenue_cr"] is not None or r["eps"] is not None]
        out.sort(key=lambda r: r["quarter_end"], reverse=True)
        if len(out) >= 4: return out
    return None

def _basis_of(quarters):
    return str(((quarters or [{}])[0] or {}).get("basis") or "")


_BASIS_STICKY_S = 30 * 86400


def fetch_quarterly(symbol, use_cache=True):
    if not symbol: return None
    sym = symbol.strip().upper()
    if not _breaker_ok(): return None
    cache = _load_json(_QUARTERLY_CACHE_FILE)
    prev = cache.get(sym) or {}
    if use_cache:
        # Rows without "v" predate basis/beat tagging -> refetch once.
        if prev.get("v") == _QUARTERLY_SCHEMA and _fresh(prev) and prev.get("quarters"):
            return prev["quarters"]
    try:    mc_code = _resolve_mc_code(sym)
    except Exception: mc_code = None
    if not mc_code:
        # Symbol not resolvable in MoneyControl -- a per-symbol MISS, not a
        # network failure. Do NOT trip the breaker (that used to disable MC for
        # the whole scan once ~3 symbols weren't in MC, cascading all rows to
        # Yahoo). Just fall through to the next source.
        return None
    try:    quarters = _fetch_quarterly_raw(mc_code)
    except Exception: quarters = None
    # A transient consolidated failure silently falls back to standalone, which
    # flips the basis between scans. If we previously had consolidated data,
    # retry consolidated once and otherwise keep the recent consolidated rows.
    if (quarters and _basis_of(quarters) == "standalone"
            and prev.get("v") == _QUARTERLY_SCHEMA
            and _basis_of(prev.get("quarters")) == "consolidated"):
        try:    retry = _fetch_quarterly_raw(mc_code, bases=("C",))
        except Exception: retry = None
        if retry:
            quarters = retry
        elif time.time() - float(prev.get("ts") or 0) <= _BASIS_STICKY_S:
            return prev["quarters"]
    if quarters and len(quarters) >= 4:
        cache = _load_json(_QUARTERLY_CACHE_FILE)
        cache[sym] = {"v": _QUARTERLY_SCHEMA, "ts": time.time(), "quarters": quarters}
        _save_json(_QUARTERLY_CACHE_FILE, cache)
        return quarters
    return None

def warm_symbols(symbols, progress_cb=None, max_workers=6):
    """
    Pre-fetch quarterly data into the disk cache. Parallelised with a small
    thread pool (default 6) so a 50-symbol warm-up takes seconds rather than
    ~a minute. The shared circuit breaker still short-circuits once MoneyControl
    starts failing, and _http_get_json handles 429s with backoff.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    syms = [s.strip().upper() for s in symbols if s and s.strip()]
    syms = list(dict.fromkeys(syms))
    out = {}
    total = len(syms)
    _reset_breaker()
    if total == 0:
        return out

    done = 0
    workers = max(1, min(int(max_workers or 1), 8))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {}
        for s in syms:
            if not _breaker_ok():
                out[s] = False
                continue
            futures[ex.submit(_warm_one, s)] = s
        for fut in as_completed(futures):
            s = futures[fut]
            try:
                out[s] = bool(fut.result())
            except Exception:
                out[s] = False
            done += 1
            if progress_cb:
                try:    progress_cb(done, total, "MoneyControl warm-up")
                except Exception: pass
    return out


def _warm_one(sym):
    if not _breaker_ok():
        return False
    try:
        return bool(fetch_quarterly(sym, use_cache=True))
    except Exception:
        return False


def shutdown():
    return None

