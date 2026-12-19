"""
Lightweight on-disk cache for Yahoo Finance OHLCV downloads.

Each symbol's dataframe is stored as a parquet (falls back to pickle) keyed by
symbol + period + interval. Entries older than CACHE_TTL_MINUTES are ignored,
so intraday re-scans are instant and don't hammer Yahoo (avoiding the
rate-limit / SSL errors seen on large universes).
"""
from __future__ import annotations

import time
from pathlib import Path

import pandas as pd

import config

_CACHE_DIR = Path(__file__).parent / config.CACHE_DIR
_CACHE_DIR.mkdir(exist_ok=True)


def _key(symbol: str) -> str:
    return f"{symbol}_{config.HISTORY_PERIOD}_{config.HISTORY_INTERVAL}".replace("^", "_idx_")


def _path(symbol: str) -> Path:
    return _CACHE_DIR / f"{_key(symbol)}.parquet"


def load(symbol: str) -> pd.DataFrame | None:
    """Return a cached dataframe if present and fresh, else None."""
    if not config.CACHE_ENABLED:
        return None
    p = _path(symbol)
    if not p.exists():
        return None
    age_min = (time.time() - p.stat().st_mtime) / 60.0
    if age_min > config.CACHE_TTL_MINUTES:
        return None
    try:
        return pd.read_parquet(p)
    except Exception:
        try:
            return pd.read_pickle(p)
        except Exception:
            return None


def save(symbol: str, df: pd.DataFrame) -> None:
    """Persist a dataframe to the cache (best-effort)."""
    if not config.CACHE_ENABLED or df is None or df.empty:
        return
    p = _path(symbol)
    try:
        df.to_parquet(p)
    except Exception:
        try:
            df.to_pickle(p)
        except Exception:
            pass


def clear() -> int:
    """Delete all cache files; return how many were removed."""
    n = 0
    for f in _CACHE_DIR.glob("*.parquet"):
        try:
            f.unlink()
            n += 1
        except Exception:
            pass
    return n

