"""
Cached fundamental-quality overlay for NSE swing-trade candidates.

This module intentionally treats fundamentals as a *quality overlay*, not the
primary timing engine. For 5-15 day swing trades, technicals decide timing;
fundamentals help avoid weak / extremely expensive / highly leveraged companies.

Data comes from yfinance `Ticker.get_info()` and is cached because it is slow
and rate-limited. Missing fields score neutrally rather than rejecting a stock.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yfinance as yf

import config
import json_store

_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "fundamentals.json"
_CACHE_FILE.parent.mkdir(exist_ok=True)

# ------------------------------------------------------------------
# In-memory cache.  The previous implementation re-read + re-parsed the entire
# JSON file for EVERY symbol lookup (even cache hits) and re-wrote it after
# every new fetch, with no lock -- so a 500-symbol scan with 24 workers spent
# most of its time on disk I/O and could corrupt the file on concurrent writes.
#
# We now load the cache exactly once into a process-wide dict guarded by a
# lock, and batch-flush dirty state at most every _FLUSH_INTERVAL_SEC.
# ------------------------------------------------------------------
_CACHE_LOCK = threading.RLock()
_CACHE_MEM: dict[str, dict[str, Any]] | None = None
_CACHE_SCHEMA = 2  # bump when FundamentalScore gains fields that old rows lack

_CACHE_DIRTY = False
_LAST_FLUSH_TS = 0.0
_FLUSH_INTERVAL_SEC = 30.0

_DEFAULTS = {
    "ENABLE_FUNDAMENTALS": True,
    "FUNDAMENTAL_CACHE_TTL_DAYS": 7,
    "FUNDAMENTAL_WEIGHT": 0.15,
    "ENABLE_FUNDAMENTAL_FILTER": False,
    "MIN_FUNDAMENTAL_SCORE": 40,
    "MIN_MARKET_CAP_CR": 1000.0,
    "MAX_TRAILING_PE": 80.0,
    "MIN_ROE_PCT": 8.0,
    "MAX_DEBT_TO_EQUITY": 150.0,
    # Enrich sparse yfinance data with Screener.in's public "top ratios" block
    # (Stock P/E, ROE, ROCE, Market Cap, ...). No login required.
    "ENABLE_SCREENER_FUNDAMENTALS": True,
}


def _cfg(name: str):
    return getattr(config, name, _DEFAULTS[name])


@dataclass
class FundamentalScore:
    symbol: str
    score: int = 50
    market_cap_cr: float | None = None
    trailing_pe: float | None = None
    forward_pe: float | None = None
    roe_pct: float | None = None
    roce_pct: float | None = None
    debt_to_equity: float | None = None
    profit_margin_pct: float | None = None
    revenue_growth_pct: float | None = None
    earnings_growth_pct: float | None = None
    reasons: list[str] = field(default_factory=list)
    source: str = "yfinance"
    # Company profile (from the same yfinance info payload, so no extra call).
    company: str | None = None
    sector: str | None = None
    industry: str | None = None
    high_52w: float | None = None
    low_52w: float | None = None
    beta: float | None = None

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "score": self.score,
            "market_cap_cr": self.market_cap_cr,
            "trailing_pe": self.trailing_pe,
            "forward_pe": self.forward_pe,
            "roe_pct": self.roe_pct,
            "roce_pct": self.roce_pct,
            "debt_to_equity": self.debt_to_equity,
            "profit_margin_pct": self.profit_margin_pct,
            "revenue_growth_pct": self.revenue_growth_pct,
            "earnings_growth_pct": self.earnings_growth_pct,
            "reasons": self.reasons,
            "source": self.source,
            "company": self.company,
            "sector": self.sector,
            "industry": self.industry,
            "high_52w": self.high_52w,
            "low_52w": self.low_52w,
            "beta": self.beta,
        }


# ------------------------------ cache helpers ------------------------------
def _load_cache() -> dict[str, dict[str, Any]]:
    """Return the process-wide fundamentals cache, loading from disk once."""
    global _CACHE_MEM
    with _CACHE_LOCK:
        if _CACHE_MEM is not None:
            return _CACHE_MEM
        if _CACHE_FILE.exists():
            try:
                _CACHE_MEM = json.loads(_CACHE_FILE.read_text()) or {}
            except Exception:
                _CACHE_MEM = {}
        else:
            _CACHE_MEM = {}
        return _CACHE_MEM


def _save_cache(cache: dict[str, dict[str, Any]] | None = None,
                force: bool = False) -> None:
    """
    Persist the in-memory cache to disk.  Called opportunistically so a big
    scan doesn't rewrite the whole JSON hundreds of times.  Pass `force=True`
    to bypass the flush interval (e.g. at shutdown or from a maintenance task).
    """
    global _CACHE_DIRTY, _LAST_FLUSH_TS
    with _CACHE_LOCK:
        # Backwards-compat: callers used to pass their own dict; treat it as an
        # assignment to the in-memory cache.
        if cache is not None and cache is not _CACHE_MEM:
            _load_cache().update(cache)
        if not _CACHE_DIRTY:
            return
        now = time.time()
        if not force and (now - _LAST_FLUSH_TS) < _FLUSH_INTERVAL_SEC:
            return
        try:
            json_store.write_json(_CACHE_FILE, _CACHE_MEM or {}, indent=0)
            _CACHE_DIRTY = False
            _LAST_FLUSH_TS = now
        except Exception:
            pass


def flush_cache() -> None:
    """Public helper -- force a flush (e.g. at process shutdown)."""
    _save_cache(force=True)


def _fresh(row: dict[str, Any]) -> bool:
    ts = float(row.get("ts", 0) or 0)
    ttl_seconds = float(_cfg("FUNDAMENTAL_CACHE_TTL_DAYS")) * 24 * 60 * 60
    return (time.time() - ts) <= ttl_seconds


def _num(v: Any) -> float | None:
    try:
        if v is None:
            return None
        x = float(v)
        if x != x:  # NaN
            return None
        return x
    except Exception:
        return None


def _pct(v: Any) -> float | None:
    """Convert yfinance decimal ratios (0.12) to percent (12.0)."""
    x = _num(v)
    return round(x * 100.0, 2) if x is not None else None


# ------------------------------ scoring logic ------------------------------
def _score_info(symbol: str, info: dict[str, Any]) -> FundamentalScore:
    market_cap = _num(info.get("marketCap"))
    market_cap_cr = round(market_cap / 1e7, 2) if market_cap is not None else None
    trailing_pe = _num(info.get("trailingPE"))
    forward_pe = _num(info.get("forwardPE"))
    roe_pct = _pct(info.get("returnOnEquity"))
    debt_to_equity = _num(info.get("debtToEquity"))
    profit_margin_pct = _pct(info.get("profitMargins"))
    revenue_growth_pct = _pct(info.get("revenueGrowth"))
    earnings_growth_pct = _pct(info.get("earningsGrowth"))

    score = 50  # neutral baseline for incomplete free data
    reasons: list[str] = []

    # Size / coverage / survivability.
    if market_cap_cr is not None:
        if market_cap_cr >= _cfg("MIN_MARKET_CAP_CR"):
            score += 12
            reasons.append(f"Market cap ₹{market_cap_cr:,.0f} cr")
        else:
            score -= 10
            reasons.append(f"⚠ Small market cap ₹{market_cap_cr:,.0f} cr")

    # Profitability.
    if roe_pct is not None:
        if roe_pct >= 20:
            score += 15
            reasons.append(f"Strong ROE {roe_pct:.0f}%")
        elif roe_pct >= _cfg("MIN_ROE_PCT"):
            score += 8
            reasons.append(f"Healthy ROE {roe_pct:.0f}%")
        elif roe_pct > 0:
            score -= 5
            reasons.append(f"⚠ Low ROE {roe_pct:.0f}%")
        else:
            score -= 12
            reasons.append(f"⚠ Negative ROE {roe_pct:.0f}%")

    if profit_margin_pct is not None:
        if profit_margin_pct >= 15:
            score += 10
            reasons.append(f"Good margins {profit_margin_pct:.0f}%")
        elif profit_margin_pct < 3:
            score -= 6
            reasons.append(f"⚠ Thin margins {profit_margin_pct:.0f}%")

    # Balance sheet.
    if debt_to_equity is not None:
        if debt_to_equity <= 50:
            score += 10
            reasons.append("Low debt/equity")
        elif debt_to_equity > _cfg("MAX_DEBT_TO_EQUITY"):
            score -= 12
            reasons.append(f"⚠ High debt/equity {debt_to_equity:.0f}")

    # Growth.
    growth_seen = False
    if revenue_growth_pct is not None:
        growth_seen = True
        if revenue_growth_pct >= 10:
            score += 8
            reasons.append(f"Revenue growth {revenue_growth_pct:.0f}%")
        elif revenue_growth_pct < -5:
            score -= 6
            reasons.append(f"⚠ Revenue decline {revenue_growth_pct:.0f}%")
    if earnings_growth_pct is not None:
        growth_seen = True
        if earnings_growth_pct >= 10:
            score += 8
            reasons.append(f"Earnings growth {earnings_growth_pct:.0f}%")
        elif earnings_growth_pct < -10:
            score -= 8
            reasons.append(f"⚠ Earnings decline {earnings_growth_pct:.0f}%")
    if not growth_seen:
        reasons.append("Growth data unavailable")

    # Valuation: avoid punishing quality companies too harshly, but cap extremes.
    pe = trailing_pe or forward_pe
    if pe is not None:
        if 0 < pe <= 25:
            score += 8
            reasons.append(f"Reasonable PE {pe:.1f}")
        elif pe <= _cfg("MAX_TRAILING_PE"):
            reasons.append(f"PE {pe:.1f}")
        else:
            score -= 10
            reasons.append(f"⚠ Expensive PE {pe:.1f}")

    if not reasons:
        reasons.append("Fundamental data mostly unavailable; neutral score")

    return FundamentalScore(
        symbol=symbol,
        score=max(0, min(100, int(round(score)))),
        market_cap_cr=market_cap_cr,
        trailing_pe=round(trailing_pe, 2) if trailing_pe is not None else None,
        forward_pe=round(forward_pe, 2) if forward_pe is not None else None,
        roe_pct=roe_pct,
        debt_to_equity=round(debt_to_equity, 2) if debt_to_equity is not None else None,
        profit_margin_pct=profit_margin_pct,
        revenue_growth_pct=revenue_growth_pct,
        earnings_growth_pct=earnings_growth_pct,
        reasons=reasons,
        company=info.get("longName") or info.get("shortName") or symbol,
        sector=info.get("sector") or None,
        industry=info.get("industry") or None,
        high_52w=_num(info.get("fiftyTwoWeekHigh")),
        low_52w=_num(info.get("fiftyTwoWeekLow")),
        beta=_num(info.get("beta")),
    )


def fetch_fundamentals(symbol: str) -> FundamentalScore:
    """Return cached/scored fundamentals for one NSE symbol."""
    global _CACHE_DIRTY
    symbol = symbol.strip().upper()
    if not _cfg("ENABLE_FUNDAMENTALS"):
        return FundamentalScore(symbol=symbol, score=50, reasons=["Fundamentals disabled"])

    cache = _load_cache()
    # Fast path: cache hit under the shared lock, no network / no rescoring.
    # Rows written before the company-profile fields existed (schema < 2) are
    # refetched once so the A+ table never shows blank company names.
    with _CACHE_LOCK:
        cached = cache.get(symbol)
        if cached and _fresh(cached) and cached.get("v", 1) >= _CACHE_SCHEMA:
            try:
                return FundamentalScore(**cached.get("score", {}))
            except Exception:
                pass  # fall through to refetch

    try:
        info = yf.Ticker(f"{symbol}.NS").get_info() or {}
        fs = _score_info(symbol, info)
    except Exception as e:
        fs = FundamentalScore(symbol=symbol, score=50, reasons=[f"Fundamental fetch failed: {e}"])

    # Fill sparse yfinance fields (and add ROCE) from Screener.in's public
    # ratios block. Fail-open: never let this break the base score.
    if _cfg("ENABLE_SCREENER_FUNDAMENTALS"):
        try:
            _enrich_with_screener(fs)
        except Exception:
            pass

    with _CACHE_LOCK:
        cache[symbol] = {"ts": time.time(), "score": fs.to_dict()}
        _CACHE_DIRTY = True
    # Opportunistic flush -- respects _FLUSH_INTERVAL_SEC so we don't
    # rewrite the JSON on every symbol during a big scan.
    _save_cache()
    return fs


def _enrich_with_screener(fs: FundamentalScore) -> None:
    """Fill missing yfinance fields and add ROCE from Screener.in in place.

    Scoring is only applied for values that yfinance did NOT already provide
    (so we never double-count), plus ROCE which is a new dimension. Mutates
    `fs.score`, `fs.reasons` and the numeric fields.
    """
    import screener_client

    ratios = screener_client.fetch_ratios(fs.symbol)
    if not ratios:
        return

    score = fs.score
    used = False

    # Market cap (Screener already reports in ₹ crore).
    mc = _num(ratios.get("market_cap_cr"))
    if fs.market_cap_cr is None and mc is not None:
        fs.market_cap_cr = round(mc, 2)
        used = True
        if mc >= _cfg("MIN_MARKET_CAP_CR"):
            score += 12
            fs.reasons.append(f"Market cap ₹{mc:,.0f} cr (Screener)")
        else:
            score -= 10
            fs.reasons.append(f"⚠ Small market cap ₹{mc:,.0f} cr (Screener)")

    # P/E.
    pe = _num(ratios.get("stock_pe"))
    if fs.trailing_pe is None and fs.forward_pe is None and pe is not None:
        fs.trailing_pe = round(pe, 2)
        used = True
        if 0 < pe <= 25:
            score += 8
            fs.reasons.append(f"Reasonable PE {pe:.1f} (Screener)")
        elif pe > _cfg("MAX_TRAILING_PE"):
            score -= 10
            fs.reasons.append(f"⚠ Expensive PE {pe:.1f} (Screener)")
        else:
            fs.reasons.append(f"PE {pe:.1f} (Screener)")

    # ROE.
    roe = _num(ratios.get("roe_pct"))
    if fs.roe_pct is None and roe is not None:
        fs.roe_pct = round(roe, 2)
        used = True
        if roe >= 20:
            score += 15
            fs.reasons.append(f"Strong ROE {roe:.0f}% (Screener)")
        elif roe >= _cfg("MIN_ROE_PCT"):
            score += 8
            fs.reasons.append(f"Healthy ROE {roe:.0f}% (Screener)")
        elif roe > 0:
            score -= 5
            fs.reasons.append(f"⚠ Low ROE {roe:.0f}% (Screener)")
        else:
            score -= 12
            fs.reasons.append(f"⚠ Negative ROE {roe:.0f}% (Screener)")

    # ROCE (new dimension not provided by yfinance) -- strong quality signal.
    roce = _num(ratios.get("roce_pct"))
    if roce is not None:
        fs.roce_pct = round(roce, 2)
        used = True
        if roce >= 20:
            score += 12
            fs.reasons.append(f"Strong ROCE {roce:.0f}% (Screener)")
        elif roce >= 12:
            score += 6
            fs.reasons.append(f"Healthy ROCE {roce:.0f}% (Screener)")
        elif roce <= 0:
            score -= 8
            fs.reasons.append(f"⚠ Negative ROCE {roce:.0f}% (Screener)")

    if used:
        fs.score = max(0, min(100, int(round(score))))
        if fs.source == "yfinance":
            fs.source = "yfinance+screener"
        else:
            fs.source = "screener"


def blend_score(technical_score: int, fundamental_score: int) -> int:
    """Blend technical and fundamental scores for live ranking."""
    if not _cfg("ENABLE_FUNDAMENTALS"):
        return int(technical_score)
    w = max(0.0, min(1.0, float(_cfg("FUNDAMENTAL_WEIGHT"))))
    return int(round(technical_score * (1.0 - w) + fundamental_score * w))


def passes_fundamental_filter(fs: FundamentalScore) -> tuple[bool, str]:
    """Optional hard fundamental filter; missing data remains neutral unless enabled threshold fails."""
    if not _cfg("ENABLE_FUNDAMENTAL_FILTER"):
        return True, ""
    min_score = _cfg("MIN_FUNDAMENTAL_SCORE")
    if fs.score < min_score:
        return False, f"fundamental score {fs.score} < {min_score}"
    return True, ""

