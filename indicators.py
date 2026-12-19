"""Pure pandas/numpy technical indicators used by the swing-trade scorer.

This intentionally replaces the small subset of pandas-ta used by the project so
installation works on newer Python versions where pandas-ta's numba dependency
may not have wheels/support yet.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def _series(values: pd.Series | pd.DataFrame, name: str | None = None) -> pd.Series:
    """Return a numeric Series, flattening one-column/DataFrame inputs if needed."""
    if isinstance(values, pd.DataFrame):
        if values.shape[1] != 1:
            raise ValueError("Expected a Series or one-column DataFrame")
        values = values.iloc[:, 0]
    out = pd.to_numeric(values, errors="coerce")
    if name is not None:
        out = out.rename(name)
    return out


def ema(close: pd.Series | pd.DataFrame, length: int = 20) -> pd.Series:
    """Exponential moving average using the standard trading EMA convention."""
    close = _series(close)
    return close.ewm(span=length, adjust=False, min_periods=length).mean()


def rma(values: pd.Series | pd.DataFrame, length: int = 14) -> pd.Series:
    """Wilder's moving average, used by RSI/ATR/ADX."""
    values = _series(values)
    return values.ewm(alpha=1.0 / length, adjust=False, min_periods=length).mean()


def rsi(close: pd.Series | pd.DataFrame, length: int = 14) -> pd.Series:
    """Relative Strength Index."""
    close = _series(close)
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = rma(gain, length)
    avg_loss = rma(loss, length)
    rs = avg_gain / avg_loss.replace(0, np.nan)
    out = 100.0 - (100.0 / (1.0 + rs))
    out = out.where(avg_loss != 0, 100.0)
    out = out.where(avg_gain != 0, 0.0)
    out = out.where(~((avg_gain == 0) & (avg_loss == 0)), 50.0)
    return out.rename(f"RSI_{length}")


def true_range(high: pd.Series | pd.DataFrame, low: pd.Series | pd.DataFrame, close: pd.Series | pd.DataFrame) -> pd.Series:
    """True range for each bar."""
    high = _series(high)
    low = _series(low)
    close = _series(close)
    prev_close = close.shift(1)
    ranges = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    )
    return ranges.max(axis=1)


def atr(high: pd.Series | pd.DataFrame, low: pd.Series | pd.DataFrame, close: pd.Series | pd.DataFrame, length: int = 14) -> pd.Series:
    """Average True Range using Wilder smoothing."""
    return rma(true_range(high, low, close), length).rename(f"ATRr_{length}")


def adx(high: pd.Series | pd.DataFrame, low: pd.Series | pd.DataFrame, close: pd.Series | pd.DataFrame, length: int = 14) -> pd.DataFrame:
    """Average Directional Index with pandas-ta-compatible column names."""
    high = _series(high)
    low = _series(low)
    close = _series(close)

    up_move = high.diff()
    down_move = -low.diff()

    plus_dm = pd.Series(
        np.where((up_move > down_move) & (up_move > 0), up_move, 0.0),
        index=high.index,
    )
    minus_dm = pd.Series(
        np.where((down_move > up_move) & (down_move > 0), down_move, 0.0),
        index=high.index,
    )

    atr_values = atr(high, low, close, length).replace(0, np.nan)
    dmp = 100.0 * rma(plus_dm, length) / atr_values
    dmn = 100.0 * rma(minus_dm, length) / atr_values
    dx = 100.0 * (dmp - dmn).abs() / (dmp + dmn).replace(0, np.nan)
    adx_values = rma(dx, length)

    return pd.DataFrame(
        {
            f"ADX_{length}": adx_values,
            f"DMP_{length}": dmp,
            f"DMN_{length}": dmn,
        },
        index=high.index,
    )


def macd(close: pd.Series | pd.DataFrame, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    """MACD line, histogram, and signal line with pandas-ta-compatible names."""
    close = _series(close)
    macd_line = ema(close, fast) - ema(close, slow)
    signal_line = macd_line.ewm(span=signal, adjust=False, min_periods=signal).mean()
    hist = macd_line - signal_line
    suffix = f"{fast}_{slow}_{signal}"
    return pd.DataFrame(
        {
            f"MACD_{suffix}": macd_line,
            f"MACDh_{suffix}": hist,
            f"MACDs_{suffix}": signal_line,
        },
        index=close.index,
    )

