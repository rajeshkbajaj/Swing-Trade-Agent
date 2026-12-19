"""
Filter out non-equity instruments (indices, ETFs, liquid/gilt funds, bond
ETFs, etc.) that frequently appear in Chartink "cash" scans but are not
tradeable swing-stock candidates and tend to score artificially high.
"""
from __future__ import annotations

import re

# Substrings / suffixes that mark an instrument as a non-equity product.
_NON_EQUITY_PATTERNS = [
    r"^NIFTY",          # all NIFTY* indices
    r"^CNX",            # legacy CNX* indices
    r"^BANKNIFTY$",
    r"ETF$",            # exchange-traded funds
    r"BEES$",           # Nippon "BeES" ETFs
    r"LIQUID",          # liquid funds (ABSLLIQUID, LIQUIDBEES, ...)
    r"GILT",            # gilt funds / bond ETFs
    r"GSEC",            # G-Sec ETFs
    r"SDL",             # state development loan ETFs
    r"BOND",
    r"IETF$",
    r"MOMENTUM50$",
    r"^GS\d",           # gilt series codes
    r"EVIETF",
]

_COMPILED = [re.compile(p) for p in _NON_EQUITY_PATTERNS]


def is_equity(symbol: str) -> bool:
    """Return True if the symbol looks like a normal tradeable equity."""
    s = symbol.strip().upper()
    if not s:
        return False
    return not any(rx.search(s) for rx in _COMPILED)


def filter_equities(symbols: list[str]) -> list[str]:
    """Keep only equity symbols, preserving order and de-duplicating."""
    seen: set[str] = set()
    out: list[str] = []
    for s in symbols:
        u = s.strip().upper()
        if u and u not in seen and is_equity(u):
            seen.add(u)
            out.append(u)
    return out

