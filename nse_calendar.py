"""
Official NSE India results / board-meeting calendar.

Why: Yahoo's `earnings_dates` misses 30-40% of NSE announce dates and is often
stale by several days. NSE's own event feed is authoritative and refreshes
intraday. We hit it directly and cache the whole calendar (single blob) for a
few hours, then look up per-symbol on the client.

NSE blocks direct API hits without browser-like session cookies, so we prime
the session by GET-ing the main page first. Failures fail-soft: the caller
falls back to Yahoo automatically.

Public API:
    nse_next_result_date(symbol) -> str | None      # ISO date
    refresh_nse_calendar(force=False) -> dict[symbol, iso_date]
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Lock

import requests

import config
import json_store

_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "nse_calendar.json"
_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)

_TTL_HOURS = 6

# In-memory memo so a 200-symbol scan doesn't re-read + re-parse the JSON blob
# once per symbol per thread. Re-validated every `_MEMO_TTL_S` seconds and
# whenever the calendar day rolls over (so "today" stays correct).
_MEMO_TTL_S = 300
_MEMO: dict[str, str] = {}
_MEMO_TS = 0.0
_MEMO_DAY: str = ""
_MEMO_LOCK = Lock()

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar",
    "Connection": "keep-alive",
}

# Multiple endpoints — NSE renames these occasionally; try each in turn.
_ENDPOINTS = [
    "https://www.nseindia.com/api/event-calendar?index=equities",
    "https://www.nseindia.com/api/corporates-board-meetings?index=equities",
]


# ---------------------------------------------------------------- cache glue
def _load_cache() -> dict:
    if not _CACHE_FILE.exists():
        return {}
    try:
        return json.loads(_CACHE_FILE.read_text())
    except Exception:
        return {}


def _save_cache(payload: dict) -> None:
    try:
        json_store.write_json(_CACHE_FILE, payload)
    except Exception:
        pass


def _fresh(payload: dict) -> bool:
    return (time.time() - float(payload.get("ts", 0) or 0)) < _TTL_HOURS * 3600


# --------------------------------------------------------------- date parser
def _parse_nse_date(s) -> str | None:
    if not s:
        return None
    s = str(s).strip()
    # NSE returns things like "10-Jul-2026", "10-Jul-2026 15:30:00",
    # "2026-07-10", or ISO with time. Try a few explicit formats first.
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d",
                "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except Exception:
            continue
    # Last resort: pandas can handle almost anything.
    try:
        import pandas as pd
        return pd.Timestamp(s).date().isoformat()
    except Exception:
        return None


def _is_results_event(row: dict) -> bool:
    """True if this event row is a 'financial results' board meeting."""
    text = " ".join(
        str(row.get(k, "")).lower()
        for k in ("purpose", "subject", "Purpose", "Subject", "bm_purpose",
                  "bm_desc", "shortDesc", "description")
    )
    if not text.strip():
        return False
    # Positive markers.
    if "result" in text or "financial statement" in text or "unaudited" in text \
            or "audited" in text:
        return True
    return False


def _extract_symbol_date(row: dict) -> tuple[str | None, str | None]:
    sym = (row.get("symbol") or row.get("Symbol")
           or row.get("bm_symbol") or row.get("scripCode") or "").strip().upper()
    raw = (row.get("date") or row.get("Date") or row.get("bm_date")
           or row.get("meetingDate") or row.get("effectiveDate"))
    return (sym or None), _parse_nse_date(raw)


# -------------------------------------------------------------------- fetch
def new_session(*warmup_pages: str) -> requests.Session:
    """Browser-like session with NSE cookies primed from the home page (+ any extra pages)."""
    session = requests.Session()
    session.headers.update(_HEADERS)
    try:
        for page in ("https://www.nseindia.com/", *warmup_pages):
            session.get(page, timeout=10, verify=False)
    except Exception:
        pass
    return session


def _fetch_calendar() -> dict[str, str]:
    """Return {symbol: earliest_upcoming_iso_date} for results events."""
    session = new_session(
        "https://www.nseindia.com/companies-listing/corporate-filings-event-calendar")

    today = date.today()
    out: dict[str, str] = {}

    # Build endpoint list: always include a today-specific parameterised URL so
    # same-day result announcements are captured (the parameterless endpoint only
    # returns future/upcoming events starting from tomorrow on NSE's side).
    today_fmt = today.strftime("%d-%m-%Y")
    horizon_fmt = (today + timedelta(days=90)).strftime("%d-%m-%Y")
    dynamic_endpoints = [
        # Same-day events: the parameterless endpoint often starts at tomorrow.
        f"https://www.nseindia.com/api/event-calendar?index=equities"
        f"&from_date={today_fmt}&to_date={today_fmt}",
        # Explicit today -> +90d range (belt & braces for same-day coverage).
        f"https://www.nseindia.com/api/event-calendar?index=equities"
        f"&from_date={today_fmt}&to_date={horizon_fmt}",
    ] + list(_ENDPOINTS)

    for url in dynamic_endpoints:
        try:
            resp = session.get(url, timeout=15, verify=False)
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception:
            continue

        # Endpoint payloads vary: sometimes a list, sometimes {"data":[...]}.
        rows: list[dict]
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = data.get("data") or data.get("rows") or []
        else:
            continue

        for row in rows:
            if not isinstance(row, dict):
                continue
            if not _is_results_event(row):
                continue
            sym, iso = _extract_symbol_date(row)
            if not sym or not iso:
                continue
            try:
                d = date.fromisoformat(iso)
            except Exception:
                continue
            if d < today:
                continue
            prev = out.get(sym)
            if prev is None or iso < prev:
                out[sym] = iso

    return out


def _prune_past(m: dict[str, str]) -> dict[str, str]:
    """
    Drop entries whose date is already in the PAST, keeping today.

    The map is cached on disk, so a blob fetched yesterday can still contain
    yesterday's events. Without this, `days_away` goes negative and those rows
    silently fall outside the scan window (they are neither "today" nor
    "upcoming"), which looked like missing data.
    """
    today = date.today()
    out: dict[str, str] = {}
    for sym, iso in (m or {}).items():
        try:
            if date.fromisoformat(iso) >= today:
                out[sym] = iso
        except Exception:
            continue
    return out


def _set_memo(m: dict[str, str]) -> None:
    """Refresh the in-memory memo (called after a successful fetch)."""
    global _MEMO, _MEMO_TS, _MEMO_DAY
    with _MEMO_LOCK:
        _MEMO = m
        _MEMO_TS = time.time()
        _MEMO_DAY = date.today().isoformat()


def refresh_nse_calendar(force: bool = False) -> dict[str, str]:
    """
    Return the cached {symbol: next_iso_result_date} map, including events
    scheduled for TODAY. Refreshes on-disk cache if stale or `force`.
    Returns empty dict on any failure.
    """
    payload = _load_cache()
    if not force and payload and _fresh(payload):
        return _prune_past(payload.get("map", {}))
    try:
        m = _fetch_calendar()
    except Exception:
        m = {}
    if m:
        _save_cache({"ts": time.time(), "map": m})
        pruned = _prune_past(m)
        _set_memo(pruned)
        return pruned
    # Fetch failed: fall back to any prior cache even if stale — better than
    # nothing during an NSE outage.
    return _prune_past(payload.get("map", {})) if payload else {}


def _memo_map() -> dict[str, str]:
    """Process-wide memo of the pruned calendar map (see notes above)."""
    global _MEMO, _MEMO_TS, _MEMO_DAY
    today_iso = date.today().isoformat()
    now = time.time()
    with _MEMO_LOCK:
        fresh = (_MEMO_DAY == today_iso) and ((now - _MEMO_TS) < _MEMO_TTL_S) and bool(_MEMO)
        if fresh:
            return _MEMO
    m = refresh_nse_calendar()
    with _MEMO_LOCK:
        _MEMO = m
        _MEMO_TS = now
        _MEMO_DAY = today_iso
        return _MEMO


def nse_next_result_date(symbol: str) -> str | None:
    """Cached per-symbol next result date from NSE (today counts), else None."""
    if not symbol:
        return None
    m = _memo_map()
    return m.get(symbol.strip().upper())

