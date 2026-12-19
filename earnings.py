"""
Earnings-blackout filter for the swing-trade agent.

Rationale: 1.5x ATR stops are inadequate for post-earnings gaps. A 5-10% gap on
results day easily blows through the stop and turns a planned 1R loss into a
2-3R loss, destroying the expectancy math. The fix is to simply not open new
positions within a few calendar days of the next release.

Data source: yfinance `Ticker.calendar` / `earnings_dates`. Both are flaky for
NSE names, so this module is intentionally fail-open: if the next earnings
date is unknown, the trade is allowed (we do NOT silently zero out the entire
watchlist just because Yahoo is having a bad day).

Caching: earnings dates change rarely, so we cache per-symbol on disk with a
multi-day TTL to keep scans fast and avoid Yahoo rate limits.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, date
from pathlib import Path

import pandas as pd
import yfinance as yf

import config
import json_store

_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "earnings.json"
_CACHE_FILE.parent.mkdir(exist_ok=True)

_MEM: dict[str, dict] = {}
_LOADED = False


def _load_cache() -> None:
    global _MEM, _LOADED
    if _LOADED:
        return
    _LOADED = True
    if _CACHE_FILE.exists():
        try:
            _MEM = json.loads(_CACHE_FILE.read_text())
        except Exception:
            _MEM = {}


def _save_cache() -> None:
    try:
        json_store.write_json(_CACHE_FILE, _MEM)
    except Exception:
        pass


def _cache_fresh(entry: dict) -> bool:
    ttl_days = float(getattr(config, "EARNINGS_CACHE_TTL_DAYS", 3))
    return (time.time() - entry.get("ts", 0)) < ttl_days * 86400


def _fetch_next_earnings(symbol: str) -> str | None:
    """Return next earnings date as ISO string, or None if unknown."""
    tkr = yf.Ticker(f"{symbol}.NS")
    today = pd.Timestamp(date.today())

    # Preferred: earnings_dates (a DataFrame indexed by datetime).
    try:
        ed = getattr(tkr, "earnings_dates", None)
        if isinstance(ed, pd.DataFrame) and not ed.empty:
            idx = pd.to_datetime(ed.index, errors="coerce").tz_localize(None)
            future = idx[idx >= today]
            if len(future) > 0:
                return future.min().date().isoformat()
    except Exception:
        pass

    # Fallback: calendar (dict or DataFrame depending on yfinance version).
    try:
        cal = tkr.calendar
        if isinstance(cal, dict):
            val = cal.get("Earnings Date")
            if isinstance(val, (list, tuple)) and val:
                val = val[0]
            if val:
                ts = pd.Timestamp(val)
                if ts >= today:
                    return ts.date().isoformat()
        elif isinstance(cal, pd.DataFrame) and not cal.empty:
            if "Earnings Date" in cal.index:
                val = cal.loc["Earnings Date"].iloc[0]
                if val is not None and pd.notna(val):
                    ts = pd.Timestamp(val)
                    if ts >= today:
                        return ts.date().isoformat()
    except Exception:
        pass

    return None


def next_earnings_date(symbol: str) -> str | None:
    """Cached next-earnings ISO date for `symbol`, or None if unknown."""
    _load_cache()
    entry = _MEM.get(symbol)
    if entry and _cache_fresh(entry):
        return entry.get("date")
    try:
        d = _fetch_next_earnings(symbol)
    except Exception:
        d = None
    _MEM[symbol] = {"date": d, "ts": time.time()}
    _save_cache()
    return d


def in_earnings_blackout(symbol: str, as_of: datetime | date | None = None) -> tuple[bool, str]:
    """
    Return (blocked, reason). Blocked=True means don't open a new trade today.
    Fails open on missing data (returns False).
    """
    if not getattr(config, "ENABLE_EARNINGS_BLACKOUT", True):
        return False, ""
    d = next_earnings_date(symbol)
    if not d:
        return False, ""
    try:
        edate = date.fromisoformat(d)
    except Exception:
        return False, ""
    today = as_of.date() if isinstance(as_of, datetime) else (as_of or date.today())
    days = (edate - today).days
    blackout = int(getattr(config, "EARNINGS_BLACKOUT_DAYS", 3))
    if 0 <= days <= blackout:
        return True, f"earnings in {days}d ({edate.isoformat()})"
    return False, ""

