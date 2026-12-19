"""
Pre-announcement run-up history.

The Results Calendar trade is "enter before results, exit before the
announcement". This module measures that move directly:

* `past_result_dates(sym)` -- past financial-results board-meeting dates from
  NSE's per-symbol event calendar (disk-cached for 7 days).
* `window_return(...)`     -- % move from an entry session to the last session
  strictly BEFORE an announce date (we never hold through the print).
* `runup_stats(sym)`       -- this stock's average move (raw and vs Nifty) in
  the `window` sessions before each past announcement, and how often it beat
  Nifty. Disk-cached for 7 days.

Prices come from Yahoo daily closes (memoised in-process for 6h).
"""
from __future__ import annotations

import json
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

import config
import json_store

_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "runup_history.json"
_SCHEMA = 1
_TTL_S = 7 * 86400
_WINDOW = 10           # sessions held before the announcement
_MIN_EVENTS = 4        # fewer past events -> no stat
_YEARS = 3
_BENCH = "^NSEI"

_LOCK = threading.RLock()
_MEM: dict | None = None
_PX_MEM: dict[str, tuple[float, pd.Series | None]] = {}
_PX_TTL_S = 6 * 3600
_SESSION = None
_SESSION_TS = 0.0


# ------------------------------------------------------------------ disk cache
def _load() -> dict:
    global _MEM
    with _LOCK:
        if _MEM is None:
            try:
                _MEM = json.loads(_CACHE_FILE.read_text())
            except Exception:
                _MEM = {}
        return _MEM


def _save() -> None:
    with _LOCK:
        try:
            _CACHE_FILE.parent.mkdir(exist_ok=True)
            json_store.write_json(_CACHE_FILE, _MEM or {})
        except Exception:
            pass


def _cached(key: str):
    row = _load().get(key)
    if row and row.get("v") == _SCHEMA and time.time() - float(row.get("ts") or 0) <= _TTL_S:
        return row.get("data")
    return None


def _put(key: str, data) -> None:
    with _LOCK:
        _load()[key] = {"v": _SCHEMA, "ts": time.time(), "data": data}
        _save()


# ------------------------------------------------------------- announce dates
def _nse_rows(sym: str, start: date, end: date) -> list[dict] | None:
    global _SESSION, _SESSION_TS
    import nse_calendar as nc
    with _LOCK:
        if _SESSION is None or time.time() - _SESSION_TS > 1800:
            _SESSION, _SESSION_TS = nc.new_session(), time.time()
        s = _SESSION
    url = ("https://www.nseindia.com/api/event-calendar?index=equities"
           f"&symbol={sym}&from_date={start:%d-%m-%Y}&to_date={end:%d-%m-%Y}")
    try:
        r = s.get(url, timeout=12, verify=False)
        if r.status_code != 200:
            return None
        j = r.json()
    except Exception:
        return None
    rows = j if isinstance(j, list) else (j.get("data") or []) if isinstance(j, dict) else []
    return [x for x in rows if isinstance(x, dict)]


def past_result_dates(sym: str, years: int = _YEARS, use_cache: bool = True) -> list[str]:
    """Ascending ISO dates of past financial-results meetings (before today)."""
    sym = (sym or "").strip().upper()
    if not sym:
        return []
    key = f"dates|{sym}"
    if use_cache:
        hit = _cached(key)
        if hit is not None:
            return list(hit)
    import nse_calendar as nc
    today = date.today()
    rows = _nse_rows(sym, today - timedelta(days=365 * years), today)
    if rows is None:
        return []          # network failure: don't cache an empty answer
    out = set()
    for row in rows:
        if not nc._is_results_event(row):
            continue
        s, iso = nc._extract_symbol_date(row)
        if iso and (not s or s == sym) and iso < today.isoformat():
            out.add(iso)
    dates = sorted(out)
    _put(key, dates)
    return dates


def announce_for_quarter(sym: str, quarter_end: str, max_days: int = 100) -> str | None:
    """First past results date after `quarter_end` (within `max_days`)."""
    try:
        qe = date.fromisoformat(str(quarter_end)[:10])
    except Exception:
        return None
    for iso in past_result_dates(sym):
        d = date.fromisoformat(iso)
        if qe < d <= qe + timedelta(days=max_days):
            return iso
    return None


# --------------------------------------------------------------------- prices
def _closes(ticker: str) -> pd.Series | None:
    with _LOCK:
        hit = _PX_MEM.get(ticker)
        if hit and time.time() - hit[0] <= _PX_TTL_S:
            return hit[1]
    s = None
    try:
        import yfinance as yf
        df = yf.Ticker(ticker).history(period=f"{_YEARS + 1}y", interval="1d", auto_adjust=True)
        if df is not None and not df.empty and "Close" in df:
            c = pd.to_numeric(df["Close"], errors="coerce").dropna()
            c.index = pd.to_datetime(c.index).tz_localize(None).normalize()
            s = c[~c.index.duplicated(keep="last")].sort_index()
    except Exception:
        s = None
    with _LOCK:
        _PX_MEM[ticker] = (time.time(), s)
    return s


def closes_for(sym: str) -> pd.Series | None:
    return _closes(f"{sym.strip().upper()}.NS")


def bench_closes() -> pd.Series | None:
    return _closes(_BENCH)


def window_return(closes: pd.Series | None, entry_day, announce_day,
                  window: int | None = None) -> tuple[float, int] | None:
    """
    % return from entry to the close of the last session strictly before
    `announce_day`. Entry is the last session on/before `entry_day`, or, when
    `window` is given, `window` sessions before the exit session.
    Returns (ret_pct, sessions_held) or None.
    """
    if closes is None or len(closes) == 0:
        return None
    try:
        ann = pd.Timestamp(announce_day).normalize()
        idx = closes.index
        exit_i = int(idx.searchsorted(ann, side="left")) - 1
        if exit_i < 0:
            return None
        if window is not None:
            entry_i = exit_i - int(window)
        else:
            entry_i = int(idx.searchsorted(pd.Timestamp(entry_day).normalize(), side="right")) - 1
        if entry_i < 0 or entry_i >= exit_i:
            return None
        # Data gap guard: the exit close must be close to the announce date.
        if (ann - idx[exit_i]).days > 7:
            return None
        p0, p1 = float(closes.iloc[entry_i]), float(closes.iloc[exit_i])
        if p0 <= 0:
            return None
        return round((p1 / p0 - 1) * 100, 2), exit_i - entry_i
    except Exception:
        return None


def runup_stats(sym: str, window: int = _WINDOW, use_cache: bool = True) -> dict | None:
    """
    {"avg_pct", "avg_excess_pct", "hit_pct", "n"} over past announcements, or
    None when fewer than `_MIN_EVENTS` usable events. `hit_pct` = share of
    events where the stock beat Nifty over the window (raw > 0 if no Nifty).
    """
    sym = (sym or "").strip().upper()
    key = f"stats|{sym}|{window}"
    if use_cache:
        hit = _cached(key)
        if hit is not None:
            return hit or None
    dates = past_result_dates(sym, use_cache=use_cache)
    if not dates:
        return None
    px = closes_for(sym)
    if px is None:
        return None
    bench = bench_closes()
    rets, excess = [], []
    for iso in dates:
        r = window_return(px, None, iso, window=window)
        if r is None:
            continue
        rets.append(r[0])
        b = window_return(bench, None, iso, window=window) if bench is not None else None
        excess.append(r[0] - b[0] if b else None)
    if len(rets) < _MIN_EVENTS:
        _put(key, {})
        return None
    ex = [e for e in excess if e is not None]
    wins = ex if len(ex) == len(rets) else rets
    out = {
        "avg_pct": round(sum(rets) / len(rets), 2),
        "avg_excess_pct": round(sum(ex) / len(ex), 2) if ex else None,
        "hit_pct": round(100.0 * sum(1 for x in wins if x > 0) / len(wins), 1),
        "n": len(rets),
    }
    _put(key, out)
    return out
