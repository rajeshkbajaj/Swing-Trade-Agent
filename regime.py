"""
Market regime detection for the swing-trade agent.

Combines two signals on the broad market to classify the tape as
RISK_ON / NEUTRAL / RISK_OFF:

  1. NIFTY vs its 200-day EMA (trend gauge)
     - Above and rising  -> trend up
     - Below and falling -> trend down
     - Mixed             -> neutral

  2. India VIX (implied-vol gauge)
     - >= REGIME_VIX_HIGH      -> stress, force risk-off
     - >= REGIME_VIX_ELEVATED  -> cap at neutral (half size)

The output is used by both the live scorer (skip / penalize new longs) and the
backtester (same rules, applied point-in-time) so live and historical
performance stay directly comparable.

Missing benchmark data fails safe to NEUTRAL rather than blocking everything.
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import Lock

import pandas as pd
import yfinance as yf

import config


@dataclass
class Regime:
    state: str          # "RISK_ON" | "NEUTRAL" | "RISK_OFF"
    size_mult: float    # position-size multiplier (0.0 = skip, 1.0 = full)
    score_penalty: int  # subtract from technical score when ranking
    reason: str

    @property
    def allow_new_longs(self) -> bool:
        return self.size_mult > 0.0


_lock = Lock()
_vix_close_cached: pd.Series | None = None
_bench_close_cached: pd.Series | None = None

# The regime needs ~200 bars for the 200-EMA + slope lookback, but the main
# scorer's HISTORY_PERIOD is only "6mo" (~126 bars). So we always pull our
# own longer benchmark history here, cached separately.
_REGIME_PERIOD = "2y"


def _load_long_series(symbol: str) -> pd.Series | None:
    """Fetch ~2y of Close for `symbol` (independent of scorer's cache)."""
    # We deliberately do NOT reuse data_cache here because its key is tied to
    # config.HISTORY_PERIOD ("6mo") which is too short for a 200-EMA.
    try:
        df = yf.download(
            symbol,
            period=_REGIME_PERIOD,
            interval="1d",
            progress=False,
            auto_adjust=False,
        )
    except Exception:
        return None
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if "Close" not in df:
        return None
    return df["Close"].dropna()


def _benchmark_close_long() -> pd.Series | None:
    """Long-history NIFTY close for the regime EMA/slope calc."""
    global _bench_close_cached
    with _lock:
        if _bench_close_cached is not None:
            return _bench_close_cached
        _bench_close_cached = _load_long_series(config.REGIME_BENCHMARK)
        return _bench_close_cached


def _vix_close() -> pd.Series | None:
    global _vix_close_cached
    with _lock:
        if _vix_close_cached is not None:
            return _vix_close_cached
        _vix_close_cached = _load_long_series(config.REGIME_VIX_SYMBOL)
        return _vix_close_cached


def _classify(nifty_close: pd.Series, vix_close: pd.Series | None,
              as_of: pd.Timestamp | None = None) -> Regime:
    if as_of is not None:
        nifty_close = nifty_close.loc[:as_of]
        if vix_close is not None:
            vix_close = vix_close.loc[:as_of]

    ema_len = int(getattr(config, "REGIME_EMA_LEN", 200))
    slope_lb = int(getattr(config, "REGIME_SLOPE_LOOKBACK", 21))

    if len(nifty_close) < max(ema_len, slope_lb) + 5:
        return Regime("NEUTRAL", getattr(config, "REGIME_NEUTRAL_SIZE_MULT", 0.5),
                      getattr(config, "REGIME_NEUTRAL_SCORE_PENALTY", 5),
                      "insufficient benchmark history")

    ema = nifty_close.ewm(span=ema_len, adjust=False).mean()
    last_close = float(nifty_close.iloc[-1])
    last_ema = float(ema.iloc[-1])
    ema_slope = float(ema.iloc[-1] - ema.iloc[-slope_lb])
    above = last_close > last_ema
    rising = ema_slope > 0

    # Base state from price vs 200EMA.
    if above and rising:
        state = "RISK_ON"
    elif not above and not rising:
        state = "RISK_OFF"
    else:
        state = "NEUTRAL"

    reason_parts = [
        f"NIFTY {last_close:.0f} {'>' if above else '<'} 200EMA {last_ema:.0f}",
        f"200EMA {'rising' if rising else 'falling'}",
    ]

    # VIX override: elevated vol never allows full risk-on; extreme vol forces
    # risk-off regardless of trend.
    if vix_close is not None and len(vix_close) > 0:
        vix = float(vix_close.iloc[-1])
        reason_parts.append(f"VIX {vix:.1f}")
        if vix >= getattr(config, "REGIME_VIX_HIGH", 22.0):
            state = "RISK_OFF"
        elif vix >= getattr(config, "REGIME_VIX_ELEVATED", 17.0):
            state = "NEUTRAL" if state == "RISK_ON" else state

    if state == "RISK_ON":
        return Regime("RISK_ON", 1.0, 0, ", ".join(reason_parts))
    if state == "RISK_OFF":
        skip = getattr(config, "REGIME_SKIP_ON_RISK_OFF", True)
        return Regime("RISK_OFF", 0.0 if skip else 0.25, 15,
                      ", ".join(reason_parts))
    return Regime("NEUTRAL",
                  getattr(config, "REGIME_NEUTRAL_SIZE_MULT", 0.5),
                  getattr(config, "REGIME_NEUTRAL_SCORE_PENALTY", 5),
                  ", ".join(reason_parts))


def current_regime() -> Regime:
    """Regime as of the latest available bar (used by the live scanner)."""
    if not getattr(config, "ENABLE_REGIME_FILTER", True):
        return Regime("RISK_ON", 1.0, 0, "regime filter disabled")

    nifty = _benchmark_close_long()
    if nifty is None or len(nifty) < 30:
        return Regime("NEUTRAL",
                      getattr(config, "REGIME_NEUTRAL_SIZE_MULT", 0.5),
                      getattr(config, "REGIME_NEUTRAL_SCORE_PENALTY", 5),
                      "benchmark unavailable")
    return _classify(nifty, _vix_close())


def regime_at(as_of: pd.Timestamp, nifty_close: pd.Series | None = None,
              vix_close: pd.Series | None = None) -> Regime:
    """Point-in-time regime for backtesting."""
    if not getattr(config, "ENABLE_REGIME_FILTER", True):
        return Regime("RISK_ON", 1.0, 0, "regime filter disabled")
    if nifty_close is None:
        nifty_close = _benchmark_close_long()
    if nifty_close is None:
        return Regime("NEUTRAL",
                      getattr(config, "REGIME_NEUTRAL_SIZE_MULT", 0.5),
                      getattr(config, "REGIME_NEUTRAL_SCORE_PENALTY", 5),
                      "benchmark unavailable")
    return _classify(nifty_close,
                     vix_close if vix_close is not None else _vix_close(),
                     as_of=as_of)

