"""
Best-effort Nifty 50 constituent fetcher.

The helper prefers the live Nifty Indices CSV, falls back to NSE's JSON API,
and caches the last successful symbol list on disk so the dashboard keeps
working even if the remote source is throttling or temporarily unavailable.

Public helpers:
    get_nifty50_symbols(force_refresh=False) -> list[str]
    refresh_nifty50_symbols(force=False) -> list[str]
    nifty50_source(force_refresh=False) -> dict[str, object]
"""
from __future__ import annotations

import csv
import io
import json
import time
from pathlib import Path
from threading import Lock

import requests

import config
import json_store

_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "nifty50_symbols.json"
_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)

# Constituents change rarely, so a 6h cache keeps reruns snappy without making
# the list stale for too long.
_TTL_SECONDS = 6 * 60 * 60

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": _UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.niftyindices.com/",
    "Connection": "keep-alive",
}

_CSV_URL = "https://www.niftyindices.com/IndexConstituent/ind_nifty50list.csv"

# Current Nifty 50 members from the live Nifty Indices CSV as of 2026-09-23.
# This is the fail-safe fallback so the sidebar never shows an empty list when
# the remote fetch is blocked or temporarily unavailable.
_FALLBACK_SYMBOLS = [
    "ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK",
    "BAJAJ-AUTO", "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL",
    "CIPLA", "COALINDIA", "DRREDDY", "EICHERMOT", "ETERNAL", "GRASIM",
    "HCLTECH", "HDFCBANK", "HDFCLIFE", "HINDALCO", "HINDUNILVR",
    "ICICIBANK", "ITC", "INFY", "INDIGO", "JSWSTEEL", "JIOFIN",
    "KOTAKBANK", "LT", "M&M", "MARUTI", "MAXHEALTH", "NTPC",
    "NESTLEIND", "ONGC", "POWERGRID", "RELIANCE", "SBILIFE",
    "SHRIRAMFIN", "SBIN", "SUNPHARMA", "TCS", "TATACONSUM", "TMPV",
    "TATASTEEL", "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO",
]

_MEMO: list[str] = []
_MEMO_TS = 0.0
_MEMO_LOCK = Lock()


def _load_cache() -> dict:
    if not _CACHE_FILE.exists():
        return {}
    try:
        raw = json.loads(_CACHE_FILE.read_text())
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_cache(symbols: list[str]) -> None:
    try:
        json_store.write_json(_CACHE_FILE, {"ts": time.time(), "symbols": symbols}, indent=2)
    except Exception:
        pass


def _fresh(payload: dict) -> bool:
    try:
        ts = float(payload.get("ts", 0) or 0)
    except Exception:
        return False
    return (time.time() - ts) < _TTL_SECONDS and bool(payload.get("symbols"))


def _fallback_symbols() -> list[str]:
    return list(_FALLBACK_SYMBOLS)


def fallback_nifty50_symbols() -> list[str]:
    """Return the built-in current Nifty 50 fallback list."""
    return _fallback_symbols()


def _normalize_symbol(value) -> str | None:
    if value is None:
        return None
    sym = str(value).strip().upper()
    return sym or None


def _extract_symbols(payload) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def add(value) -> None:
        sym = _normalize_symbol(value)
        if sym and sym not in seen and sym != "NIFTY 50":
            seen.add(sym)
            out.append(sym)

    def walk(node) -> None:
        if node is None:
            return
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            add(node)
            return

        # Common NSE payload shapes.
        for key in (
            "symbol",
            "Symbol",
            "tradingSymbol",
            "trading_symbol",
            "identifier",
            "Identifier",
            "name",
        ):
            if key in node:
                add(node.get(key))
                break

        # Recurse through nested containers that may hold the constituents.
        for key in ("data", "rows", "stocks", "constituents"):
            if key in node:
                walk(node.get(key))

    walk(payload)
    return out


def _extract_symbols_from_csv(text: str) -> list[str]:
    try:
        reader = csv.DictReader(io.StringIO(text))
    except Exception:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for row in reader:
        if not isinstance(row, dict):
            continue
        sym = _normalize_symbol(row.get("Symbol") or row.get("symbol"))
        if not sym:
            continue
        series = str(row.get("Series") or row.get("series") or "").strip().upper()
        if series and series != "EQ":
            continue
        if sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def _fetch_live() -> list[str]:
    session = requests.Session()
    session.headers.update(_HEADERS)

    # Try the Nifty Indices CSV first; it is the most direct constituent source.
    try:
        resp = session.get(_CSV_URL, timeout=20, verify=False)
        if resp.status_code == 200:
            symbols = _extract_symbols_from_csv(resp.text)
            if symbols:
                return symbols
    except Exception:
        pass

    # Fallback to NSE's JSON API in case the CSV endpoint is unavailable.
    try:
        session.get("https://www.nseindia.com/", timeout=10, verify=False)
    except Exception:
        pass

    for url in (
        "https://www.nseindia.com/api/equity-stockIndices?index=NIFTY%2050",
        "https://www.nseindia.com/api/equity-stockIndices?index=NIFTY%2050",
    ):
        try:
            resp = session.get(url, timeout=15, verify=False)
            if resp.status_code != 200:
                continue
            data = resp.json()
        except Exception:
            continue

        symbols = _extract_symbols(data)
        if symbols:
            return symbols

    return []


def refresh_nifty50_symbols(force: bool = False) -> list[str]:
    """Refresh the cached constituent list, returning the best known symbols."""
    global _MEMO_TS
    with _MEMO_LOCK:
        if not force and _MEMO and (time.time() - _MEMO_TS) < _TTL_SECONDS:
            return list(_MEMO)

        if not force:
            cached = _load_cache()
            if _fresh(cached):
                symbols = [s for s in cached.get("symbols", []) if isinstance(s, str) and s.strip()]
                if symbols:
                    _MEMO[:] = symbols
                    _MEMO_TS = float(cached.get("ts", time.time()))
                    return list(symbols)

        symbols = _fetch_live()
        if symbols:
            _MEMO[:] = symbols
            _MEMO_TS = time.time()
            _save_cache(symbols)
            return list(symbols)

        cached = _load_cache()
        symbols = [s for s in cached.get("symbols", []) if isinstance(s, str) and s.strip()]
        if symbols:
            _MEMO[:] = symbols
            _MEMO_TS = float(cached.get("ts", time.time()))
            return list(symbols)

        symbols = _fallback_symbols()
        _MEMO[:] = symbols
        _MEMO_TS = time.time()
        _save_cache(symbols)
        return list(symbols)


# Back-compat alias with the less chatty name used by callers.
def get_nifty50_symbols(force_refresh: bool = False) -> list[str]:
    return refresh_nifty50_symbols(force=force_refresh)


def nifty50_source(force_refresh: bool = False) -> dict:
    syms = get_nifty50_symbols(force_refresh=force_refresh) or fallback_nifty50_symbols()
    return {"symbols": syms, "url": None, "name": "Nifty 50 only"}


if __name__ == "__main__":
    symbols = get_nifty50_symbols(force_refresh="--refresh" in __import__("sys").argv)
    print(f"{len(symbols)} symbols")
    for sym in symbols:
        print(sym)


