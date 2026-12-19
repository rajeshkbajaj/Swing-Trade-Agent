"""
Watchlist / entry tracker for analysed stocks.

Workflow: after you analyse the ranked picks in the Scan tab, add the ones you
like to a persistent watchlist with a desired ENTRY level. The tracker then
fetches the live price and tells you when each stock has reached its "right
entry" zone, so you don't have to eyeball charts all day.

Two entry styles are supported per stock:
  - "dip"      : buy-the-pullback. Trigger when live price FALLS to <= entry.
  - "breakout" : buy-the-breakout.  Trigger when live price RISES to >= entry.

A tolerance band (`tol_pct`) defines the "near entry" warning zone before the
hard trigger. All state is persisted to `<cache>/watchlist.json`; fail-open
everywhere so a corrupt file never breaks the UI.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import config
import json_store

_FILE = Path(__file__).parent / config.CACHE_DIR / "watchlist.json"
_FILE.parent.mkdir(exist_ok=True)

VALID_ENTRY_TYPES = ("dip", "breakout")


# --------------------------------------------------------------- persistence
def load() -> list[dict]:
    if not _FILE.exists():
        return []
    try:
        data = json.loads(_FILE.read_text())
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save(items: list[dict]) -> None:
    try:
        json_store.write_json(_FILE, items, indent=0)
    except Exception:
        pass


# --------------------------------------------------------------- mutations
def add_item(
    symbol: str,
    entry_price: float,
    *,
    entry_type: str = "dip",
    tol_pct: float = 1.5,
    stop: float | None = None,
    target: float | None = None,
    score: float | None = None,
    notes: str = "",
) -> None:
    """Add (or update) a watchlist entry keyed by symbol (idempotent)."""
    sym = (symbol or "").strip().upper()
    if not sym:
        return
    et = entry_type if entry_type in VALID_ENTRY_TYPES else "dip"
    items = load()
    row = {
        "symbol": sym,
        "entry_price": round(float(entry_price), 2) if entry_price else None,
        "entry_type": et,
        "tol_pct": float(tol_pct),
        "stop": round(float(stop), 2) if stop else None,
        "target": round(float(target), 2) if target else None,
        "score": round(float(score), 1) if score is not None else None,
        "notes": notes or "",
        "added_at": time.strftime("%Y-%m-%d %H:%M"),
    }
    # Replace existing entry for the same symbol.
    items = [it for it in items if str(it.get("symbol", "")).upper() != sym]
    items.append(row)
    save(items)


def remove(symbol: str) -> None:
    sym = (symbol or "").strip().upper()
    items = [it for it in load() if str(it.get("symbol", "")).upper() != sym]
    save(items)


def clear() -> None:
    save([])


def symbols() -> list[str]:
    return [str(it.get("symbol", "")).upper() for it in load() if it.get("symbol")]


# --------------------------------------------------------------- evaluation
def _status(entry_type: str, entry: float | None, live: float | None,
            tol_pct: float) -> tuple[str, float | None]:
    """
    Return (status_label, distance_to_entry_pct).

    distance_to_entry_pct is signed: how far the live price still has to travel
    to reach the trigger, as a % of entry. 0 or negative => trigger reached.
    """
    if entry is None or live is None or entry <= 0:
        return "no price", None
    tol = max(0.0, float(tol_pct)) / 100.0

    if entry_type == "breakout":
        # Need price to RISE to entry. Distance = how far below entry we are.
        dist = (entry - live) / entry * 100.0
        if live >= entry:
            return "ENTRY NOW", dist
        if live >= entry * (1 - tol):
            return "Near entry", dist
        return "Waiting", dist

    # Default: dip / buy-the-pullback. Need price to FALL to entry.
    dist = (live - entry) / entry * 100.0
    if live <= entry:
        return "ENTRY NOW", dist
    if live <= entry * (1 + tol):
        return "Near entry", dist
    return "Waiting", dist


def evaluate(price_map: dict[str, float] | None = None) -> list[dict]:
    """
    Return one enriched row per watchlist item with live price and entry status.
    `price_map` maps SYMBOL -> live price; symbols missing from it show 'no price'.
    Rows are sorted so actionable ones (ENTRY NOW, then Near entry) float to top,
    then by absolute distance to entry.
    """
    price_map = {k.upper(): v for k, v in (price_map or {}).items()}
    rows: list[dict] = []
    for it in load():
        sym = str(it.get("symbol", "")).upper()
        entry = it.get("entry_price")
        live = price_map.get(sym)
        et = it.get("entry_type", "dip")
        tol = it.get("tol_pct", 1.5)
        status, dist = _status(et, entry, live, tol)

        # Distance to stop/target for context (relative to live).
        def _pct(a, b):
            try:
                return round((a - b) / b * 100.0, 1) if (a and b) else None
            except Exception:
                return None

        rows.append({
            "Symbol": sym,
            "Status": status,
            "Type": et,
            "Entry": entry,
            "Live": round(live, 2) if live is not None else None,
            "Dist to Entry %": round(dist, 1) if dist is not None else None,
            "Stop": it.get("stop"),
            "Target": it.get("target"),
            "To Stop %": _pct(it.get("stop"), live) if live else None,
            "To Target %": _pct(it.get("target"), live) if live else None,
            "Score": it.get("score"),
            "Notes": it.get("notes", ""),
            "Added": it.get("added_at", ""),
        })

    order = {"ENTRY NOW": 0, "Near entry": 1, "Waiting": 2, "no price": 3}
    rows.sort(key=lambda r: (order.get(r["Status"], 9),
                             abs(r["Dist to Entry %"]) if r["Dist to Entry %"] is not None else 1e9))
    return rows


def live_prices(syms: list[str]) -> dict[str, float]:
    """
    Fetch latest close for each symbol, reusing paper_broker's batch downloader.
    Fail-open: returns whatever it could fetch.
    """
    syms = [s.strip().upper() for s in syms if s and s.strip()]
    if not syms:
        return {}
    out: dict[str, float] = {}
    try:
        from paper_broker import _latest_bars, _last_close
        bars = _latest_bars(syms, days=3)
        for s in syms:
            c = _last_close(bars.get(s))
            if c is not None:
                out[s] = float(c)
    except Exception:
        pass
    return out

