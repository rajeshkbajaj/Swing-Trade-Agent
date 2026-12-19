"""
Fetch stock / F&O calls from a Telegram channel (Telethon) and extract NSE symbols,
the view (CE/breakout = BULL, PE/breakdown = BEAR), option strike and any levels.
Setup (one time):
  1. pip install telethon
  2. Get api_id / api_hash from https://my.telegram.org  -> API development tools
  3. Put in .env:  TG_API_ID, TG_API_HASH, TG_GROUP
  4. python telegram_calls.py --days 120   (first run asks for phone + login code)
Output: output/telegram_calls.csv
        (date, symbol, direction, strike, opt, entry, target, sl, text)
"""
from __future__ import annotations
import argparse
import asyncio
import difflib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pandas as pd

import json_store
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:  # pragma: no cover
    pass
OUT = Path(__file__).parent / "output"
OUT.mkdir(exist_ok=True)
CALLS_CSV = OUT / "telegram_calls.csv"
_VALID_CACHE = OUT / "valid_symbols_cache.json"
_STOP = {
    "BUY", "SELL", "SL", "TGT", "TARGET", "CMP", "ENTRY", "STOPLOSS", "STOP", "LOSS",
    "NSE", "BSE", "NIFTY", "BANKNIFTY", "FINNIFTY", "CALL", "PUT", "CE", "PE", "RS",
    "SWING", "TRADE", "ABOVE", "BELOW", "NEAR", "RANGE", "HOLD", "BOOK", "PROFIT",
    "THE", "AND", "FOR", "ALL", "NEW", "TODAY", "LONG", "SHORT", "DAY", "WEEK",
    # chat / disclaimer words that are not tickers
    "FIGURES", "FEW", "PLEASE", "NOTE", "GOOD", "HAVE", "STOCK", "OPTION", "OPTIONS",
    "SUPPORT", "VIEW", "OR", "AFTER", "HIGH", "LOW", "LOCK", "PRIME", "FUTURES", "FUTURE",
    "MODIFY", "MIDCAP", "MIDCP", "CP", "TO", "PING", "IF", "FULL", "EQUITY", "MOMENTUM",
    "INTRA", "INTRADAY", "DISCLAIMER", "CALLS", "NOT", "ARE", "THESE", "LEVELS",
    "OPINIONS", "EDUCATIONAL", "PURPOSES", "BASED", "RESEARCH", "CONSULT", "YOUR",
    "FINANCIAL", "ADVISOR", "BEFORE", "INVESTING", "SEBI", "REGISTERED", "BREAKOUT",
    "BREAKDOWN", "UPDATE", "MADE", "DONE", "HIT", "TRAIL", "EXIT", "ENTER", "WITH", "FROM",
    "THIS", "THAT", "WILL", "CAN", "YOU", "OUR", "WE", "IN", "ON", "AT", "IS", "IT", "OF",
    "AS", "BE", "BY", "NO", "YES", "SO", "UP", "DOWN", "MORE", "LESS", "MARKET", "PRICE",
    "VOLUME", "TREND", "SIDEWAYS", "BULLISH", "BEARISH", "STRIKE", "EXPIRY",
}
_ALIASES = {
    "BHARTIAIRTEL": "BHARTIARTL", "AIRTEL": "BHARTIARTL",
    "AMBUJA": "AMBUJACEM", "CONFORGE": "COFORGE", "HAVELS": "HAVELLS",
}
_NUM = r"(\d[\d,]*\.?\d*)"
def _num(s: str) -> float | None:
    try:
        return float(s.replace(",", ""))
    except Exception:
        return None
def _first(pattern: str, text: str) -> float | None:
    m = re.search(pattern, text, flags=re.I)
    return _num(m.group(1)) if m else None
def parse_message(text: str, known: set[str] | None = None) -> list[dict]:
    """Return list of {symbol, direction, strike, opt, entry, target, sl} in one message."""
    if not text:
        return []
    out: list[dict] = []
    # split multi-call messages on blank lines / numbered bullets
    blocks = [b for b in re.split(r"\n\s*\n|\n(?=\s*\d+[\).])", text) if b.strip()] or [text]
    for b in blocks:
        syms: list[str] = []
        for m in re.finditer(r"\b([A-Z][A-Z0-9&\-]{1,14})\b", b.upper()):
            s = m.group(1)
            if s in _STOP or s.isdigit():
                continue
            if known is not None and s not in known:
                # tolerate channel typos (BHARTIAIRTEL -> BHARTIARTL, CONFORGE -> COFORGE)
                alias = _ALIASES.get(s)
                if alias is None and len(s) >= 6:
                    near = difflib.get_close_matches(s, known, n=1, cutoff=0.85)
                    alias = near[0] if near else None
                if alias is None:
                    continue
                s = alias
            elif known is None:
                s = _ALIASES.get(s, s)
            if s not in syms:
                syms.append(s)
        if not syms:
            continue
        mo = re.search(r"\b(\d{2,6})\s*(CE|PE)\b", b.upper())
        low = b.lower()
        if mo:
            direction = "BULL" if mo.group(2) == "CE" else "BEAR"
        elif re.search(r"breakdown|sell|short", low):
            direction = "BEAR"
        elif re.search(r"breakout|buy|long|high", low):
            direction = "BULL"
        else:
            direction = ""
        entry = _first(r"(?:buy|entry|cmp|above|near|@)\D{0,12}" + _NUM, b)
        target = _first(r"(?:tgt|target|t1)\D{0,8}" + _NUM, b)
        sl = _first(r"(?:sl|stop\s*loss|stoploss)\D{0,8}" + _NUM, b)
        # With a known-symbol filter a block may list several stocks: keep them all.
        for sym in (syms if known is not None else syms[:1]):
            out.append({
                "symbol": sym,
                "direction": direction,
                "strike": float(mo.group(1)) if mo else None,
                "opt": mo.group(2) if mo else "",
                "entry": entry,
                "target": target,
                "sl": sl,
            })
    return out
def validate_symbols(symbols: set[str]) -> set[str]:
    """Keep only symbols that resolve to a real NSE ticker on Yahoo (cached)."""
    cache: dict[str, bool] = {}
    if _VALID_CACHE.exists():
        try:
            cache = json.loads(_VALID_CACHE.read_text())
        except Exception:
            cache = {}
    todo = [s for s in sorted(symbols) if s not in cache]
    if todo:
        import yfinance as yf
        for s in todo:
            try:
                cache[s] = not yf.Ticker(f"{s}.NS").history(period="5d").empty
            except Exception:
                cache[s] = False
        json_store.write_json(_VALID_CACHE, cache)
    return {s for s in symbols if cache.get(s)}
def _squash(s: str) -> str:
    """Lowercase and drop all whitespace so 'SEBI Registered)' matches 'SEBI Registered )'."""
    return re.sub(r"\s+", "", s).lower()


async def _fetch(groups: list[str], days: int) -> list[tuple[datetime, str]]:
    from telethon import TelegramClient  # type: ignore
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows: list[tuple[datetime, str]] = []
    async with TelegramClient(str(Path(__file__).parent / "tg"), api_id, api_hash) as client:
        for group in groups:
            try:
                entity = await client.get_entity(int(group) if group.lstrip("-").isdigit() else group)
            except Exception:
                entity = None
                want = _squash(group)
                async for d in client.iter_dialogs():
                    if (d.name and want in _squash(d.name)) or str(d.id) == group:
                        entity = d.entity
                        break
                if entity is None:
                    print(f"Group not found, skipping: {group}")
                    continue
            async for msg in client.iter_messages(entity, offset_date=None):
                if msg.date < since:
                    break
                if msg.message:
                    rows.append((msg.date, msg.message))
    return rows
def load_known_symbols() -> set[str] | None:
    try:
        from fno_list import FNO_SYMBOLS
        known = set(FNO_SYMBOLS)
    except Exception:
        known = set()
    try:
        from nifty50_universe import fallback_nifty50_symbols
        known |= set(fallback_nifty50_symbols())
    except Exception:
        pass
    return known or None
def build_calls(rows: list[tuple[datetime, str]], known: set[str] | None) -> pd.DataFrame:
    recs = []
    for dt, text in rows:
        for c in parse_message(text, known):
            recs.append({"date": dt.astimezone().date().isoformat(), **c, "text": text[:300]})
    df = pd.DataFrame(recs)
    if not df.empty and known is None:
        # open-ended mode: drop anything that is not a real NSE ticker
        df = df[df["symbol"].isin(validate_symbols(set(df["symbol"])))]
    if not df.empty:
        # keep the most informative row per (date, symbol): option calls first
        df["_rank"] = (df["opt"].fillna("").astype(str) != "").astype(int) * 2 + (df["direction"] != "").astype(int)
        df = (df.sort_values(["date", "_rank"], ascending=[True, False])
                .drop_duplicates(["date", "symbol"]).drop(columns="_rank")
                .reset_index(drop=True))
    return df
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group",
                    default=os.getenv("TG_GROUPS") or os.getenv("TG_GROUP", ""))
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--any-symbol", action="store_true",
                    help="Do not restrict to known F&O/Nifty symbols; non-tickers are "
                         "removed by validating each symbol against Yahoo.")
    a = ap.parse_args()
    groups = [g.strip() for g in a.group.split(",") if g.strip()]
    if not groups:
        raise SystemExit("Set TG_GROUPS (comma-separated) in .env or pass --group")
    rows = asyncio.run(_fetch(groups, a.days))
    known = None if a.any_symbol else load_known_symbols()
    df = build_calls(rows, known)
    df.to_csv(CALLS_CSV, index=False)
    print(f"{len(rows)} messages -> {len(df)} calls saved to {CALLS_CSV}")
if __name__ == "__main__":
    main()