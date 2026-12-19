"""
Look up the sector for NSE symbols via yfinance, with a persistent JSON cache.

yfinance's `Ticker.info` is slow and rate-limited, so results are cached to
disk forever (sectors rarely change) and only missing symbols are fetched,
in parallel.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Lock

import yfinance as yf

import json_store

_CACHE_FILE = Path(__file__).parent / ".cache" / "sectors.json"
_CACHE_FILE.parent.mkdir(exist_ok=True)
_lock = Lock()


def _load_cache() -> dict[str, str]:
    if _CACHE_FILE.exists():
        try:
            return json.loads(_CACHE_FILE.read_text())
        except Exception:
            return {}
    return {}


def _save_cache(cache: dict[str, str]) -> None:
    try:
        json_store.write_json(_CACHE_FILE, cache, indent=0)
    except Exception:
        pass


def _fetch_one(symbol: str) -> tuple[str, str]:
    """
    Return (symbol, sector) for `symbol`. Tries the cheap `fast_info` path
    first (~50ms) and only falls back to the slow `get_info()` (~2-5s) if the
    fast one doesn't expose a sector. This mirrors the same fast-first pattern
    used by results_calendar._shares_outstanding.
    """
    try:
        tkr = yf.Ticker(f"{symbol}.NS")
        fast = getattr(tkr, "fast_info", None)
        if fast is not None:
            for k in ("sector", "Sector"):
                v = getattr(fast, k, None) if not isinstance(fast, dict) else fast.get(k)
                if v:
                    return symbol, str(v)
        info = tkr.get_info() or {}
        sector = info.get("sector") or "Unknown"
    except Exception:
        sector = "Unknown"
    return symbol, sector


def get_sectors(symbols: list[str], max_workers: int = 12) -> dict[str, str]:
    """Return {symbol: sector}, fetching only the ones not already cached."""
    cache = _load_cache()
    missing = [s for s in symbols if s not in cache]

    if missing:
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futures = {ex.submit(_fetch_one, s): s for s in missing}
            for fut in as_completed(futures):
                try:
                    sym, sector = fut.result()
                    cache[sym] = sector
                except Exception:
                    cache[futures[fut]] = "Unknown"
        with _lock:
            _save_cache(cache)

    return {s: cache.get(s, "Unknown") for s in symbols}

