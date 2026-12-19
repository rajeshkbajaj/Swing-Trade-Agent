"""
Single source of truth for swing-trade feature engineering, the quality gate,
and the 0-100 scoring rules.

Both the live scorer (`swing_scorer.analyze`) and the historical validator
(`backtest.py`) import from here, so a score of 70 in production means exactly
the same thing as a 70 in the backtest. Previously the two had drifted apart
(the live scorer had extra 52-week-high / relative-strength rules the backtest
lacked), which made backtest numbers untrustworthy.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

import config
import indicators as ta

# ------------------------------------------------------------------ features
def compute_features(df: pd.DataFrame, benchmark_close: pd.Series | None = None) -> pd.DataFrame:
    """
    Add every indicator/feature the scorer needs as columns. Safe to call on any
    OHLCV frame (Open/High/Low/Close/Volume). Returns a new frame; does not
    mutate the input. Rows with NaN features should be dropped by the caller
    *after* this (so rolling windows can warm up).
    """
    df = df.copy()
    df["EMA20"] = ta.ema(df["Close"], length=20)
    df["EMA50"] = ta.ema(df["Close"], length=50)
    df["RSI"] = ta.rsi(df["Close"], length=14)

    adx_df = ta.adx(df["High"], df["Low"], df["Close"], length=14)
    df["ADX"] = adx_df["ADX_14"] if adx_df is not None else 0.0

    df["ATR"] = ta.atr(df["High"], df["Low"], df["Close"], length=14)

    macd_df = ta.macd(df["Close"])
    if macd_df is not None:
        df = df.join(macd_df)

    df["VOL_AVG20"] = df["Volume"].rolling(20).mean()
    df["CLOSE_20D_MEAN"] = df["Close"].rolling(20).mean()
    df["HIGH_252"] = df["High"].rolling(252, min_periods=20).max()
    df["LOW_252"] = df["Low"].rolling(252, min_periods=20).min()
    df["RET_63"] = df["Close"] / df["Close"].shift(63) - 1.0

    # Liquidity / volatility quality features.
    df["ATR_PCT"] = df["ATR"] / df["Close"]
    df["TURNOVER20"] = (df["Close"] * df["Volume"]).rolling(20).mean()

    # Distance above EMA20 (used for the "extended / pullback" rules).
    df["EXT_EMA20"] = (df["Close"] - df["EMA20"]) / df["EMA20"]

    # Relative strength baseline: benchmark's own 63-day return aligned by date.
    if benchmark_close is not None and len(benchmark_close) > 63:
        bench_ret63 = benchmark_close / benchmark_close.shift(63) - 1.0
        df["BENCH_RET_63"] = bench_ret63.reindex(df.index).ffill()
    else:
        df["BENCH_RET_63"] = pd.NA

    # ------------------------------------------------------------------
    # Breakout / base-structure features (Minervini / Darvas style).
    # ------------------------------------------------------------------
    # Volatility contraction: percentile rank of today's ATR% in the last 63d.
    # A low rank (bottom quintile) means the stock is "coiled" -- classic
    # pre-breakout condition. rolling().rank(pct=True) needs pandas >= 1.4.
    try:
        df["ATR_PCT_RANK_63"] = df["ATR_PCT"].rolling(63, min_periods=20).rank(pct=True)
    except Exception:
        df["ATR_PCT_RANK_63"] = pd.NA
    df["VOL_CONTRACTED"] = df["ATR_PCT_RANK_63"] <= 0.20

    # Base structure: pullback depth and days-since prior 63-day high. Good
    # swing setups are 3-8 week (15-40 trading-day) bases <25% deep.
    df["HIGH_63"] = df["High"].rolling(63, min_periods=20).max()

    def _days_since_max(arr: np.ndarray) -> float:
        # argmax finds the FIRST occurrence in the window; days-since-high is
        # (window_len - 1 - position_of_max). Older max = larger DSH.
        if len(arr) == 0:
            return np.nan
        return float(len(arr) - 1 - int(np.argmax(arr)))

    df["DAYS_SINCE_HIGH_63"] = (
        df["High"].rolling(63, min_periods=20).apply(_days_since_max, raw=True)
    )
    df["BASE_DEPTH"] = (df["HIGH_63"] - df["Close"]) / df["HIGH_63"]

    # Pivot high breakout (Darvas): today's close breaks the max High of the
    # prior 20 days on above-average volume. shift(1) prevents lookahead.
    df["PIVOT_HIGH_20"] = df["High"].shift(1).rolling(20).max()
    df["PIVOT_LOW_20"] = df["Low"].shift(1).rolling(20).min()
    df["PIVOT_BREAKOUT"] = (
        (df["Close"] > df["PIVOT_HIGH_20"])
        & (df["Volume"] > 1.5 * df["VOL_AVG20"])
    )
    df["PIVOT_BREAKDOWN"] = (
        (df["Close"] < df["PIVOT_LOW_20"])
        & (df["Volume"] > 1.5 * df["VOL_AVG20"])
    )

    # ------------------------------------------------------------------
    # Relative-strength LINE (Minervini): Close / benchmark_close ratio.
    # RS at a new 63-day high = leader making fresh RS highs = strongest signal.
    # ------------------------------------------------------------------
    if benchmark_close is not None and len(benchmark_close) > 63:
        aligned_bench = benchmark_close.reindex(df.index).ffill()
        rs = df["Close"] / aligned_bench
        df["RS_RATIO"] = rs
        rs_high = rs.rolling(63, min_periods=20).max()
        # Small epsilon so float noise doesn't miss an "equal" new high.
        df["RS_NEW_HIGH_63"] = rs >= (rs_high * 0.9995)
    else:
        df["RS_RATIO"] = pd.NA
        df["RS_NEW_HIGH_63"] = False

    # ------------------------------------------------------------------
    # Multi-timeframe confirmation: weekly RSI + weekly EMA20.
    # Weekly bar closes on Friday. We SHIFT weekly features by one bar before
    # broadcasting back to daily -- guarantees no lookahead (a daily row on
    # Wed only ever sees LAST week's completed weekly, not the still-open one).
    # ------------------------------------------------------------------
    try:
        weekly = (
            df[["Open", "High", "Low", "Close", "Volume"]]
            .resample("W-FRI")
            .agg({"Open": "first", "High": "max", "Low": "min",
                  "Close": "last", "Volume": "sum"})
            .dropna(how="any")
        )
        if len(weekly) > 25:
            w_rsi = ta.rsi(weekly["Close"], length=14)
            w_ema20 = ta.ema(weekly["Close"], length=20)
            w_rising = (w_ema20 > w_ema20.shift(1))

            # shift(1) so today's daily bar uses the PRIOR completed weekly bar.
            df["WEEKLY_CLOSE"] = weekly["Close"].shift(1).reindex(df.index, method="ffill")
            df["WEEKLY_RSI"] = w_rsi.shift(1).reindex(df.index, method="ffill")
            df["WEEKLY_EMA20"] = w_ema20.shift(1).reindex(df.index, method="ffill")
            df["WEEKLY_EMA20_RISING"] = w_rising.shift(1).reindex(df.index, method="ffill")
        else:
            df["WEEKLY_CLOSE"] = pd.NA
            df["WEEKLY_RSI"] = pd.NA
            df["WEEKLY_EMA20"] = pd.NA
            df["WEEKLY_EMA20_RISING"] = pd.NA
    except Exception:
        df["WEEKLY_CLOSE"] = pd.NA
        df["WEEKLY_RSI"] = pd.NA
        df["WEEKLY_EMA20"] = pd.NA
        df["WEEKLY_EMA20_RISING"] = pd.NA

    # Sector-RS flag: filled by callers who know the symbol's sector and the
    # current top-tier sectors. Left False by default so single-symbol calls
    # still work; see scoring.top_sectors_by_return() for the ranker.
    if "SECTOR_TOP" not in df.columns:
        df["SECTOR_TOP"] = False

    return df


# -------------------------------------------------------------- quality gate
def passes_quality(row: pd.Series) -> tuple[bool, str]:
    """
    Hard filter applied before a stock can be picked. Returns (ok, reason).
    Keeps illiquid penny stocks and dead / hyper-volatile names out.
    """
    if not getattr(config, "ENABLE_QUALITY_FILTERS", True):
        return True, ""

    price = float(row["Close"])
    if price < config.MIN_PRICE:
        return False, f"price < ₹{config.MIN_PRICE:g}"

    turnover = float(row.get("TURNOVER20", 0) or 0)
    min_turnover_rupees = config.MIN_TURNOVER_CR * 1e7  # 1 crore = 1e7
    if turnover < min_turnover_rupees:
        return False, f"turnover < ₹{config.MIN_TURNOVER_CR:g} cr"

    atr_pct = row.get("ATR_PCT", None)
    if atr_pct is not None and pd.notna(atr_pct):
        atr_pct = float(atr_pct)
        if atr_pct < config.ATR_PCT_MIN:
            return False, "ATR% too low (illiquid/dead)"
        if atr_pct > config.ATR_PCT_MAX:
            return False, "ATR% too high (too volatile)"

    return True, ""


# --------------------------------------------------------------- score rules
def score_row(row: pd.Series) -> tuple[int, list[str]]:
    """
    Apply the swing-trade scoring rules to a single feature row.
    Returns (score 0-100, reasons). Identical logic for live + backtest.

    When `config.SCORING_V2` is on, the evidence-based weights in
    `score_row_v2` are used instead (see research/component_audit.py).
    """
    if getattr(config, "SCORING_V2", False):
        return score_row_v2(row)
    return _score_row_v1(row)


def _score_row_v1(row: pd.Series) -> tuple[int, list[str]]:
    """Original hand-tuned weights (kept so A/B tests can compare directly)."""
    score = 0
    reasons: list[str] = []

    # Trend stack.
    if row["Close"] > row["EMA20"] > row["EMA50"]:
        score += 25
        reasons.append("Uptrend: price > EMA20 > EMA50")

    # Momentum (RSI).
    rsi = row["RSI"]
    if pd.notna(rsi):
        if 50 <= rsi <= 65:
            score += 20
            reasons.append(f"RSI in healthy zone ({rsi:.0f})")
        elif 45 <= rsi < 50:
            score += 10
            reasons.append(f"RSI recovering ({rsi:.0f})")
        elif rsi > 75:
            score -= 10
            reasons.append(f"⚠ Overbought RSI ({rsi:.0f})")

    # MACD.
    if "MACD_12_26_9" in row and "MACDs_12_26_9" in row:
        m, s = row.get("MACD_12_26_9"), row.get("MACDs_12_26_9")
        if pd.notna(m) and pd.notna(s) and m > s:
            score += 15
            reasons.append("MACD bullish (above signal)")

    # Trend strength (ADX).
    adx = row.get("ADX", 0)
    if pd.notna(adx):
        if adx > 25:
            score += 15
            reasons.append(f"Strong trend (ADX {adx:.0f})")
        elif adx > 20:
            score += 8
            reasons.append(f"Trend forming (ADX {adx:.0f})")

    # Volume surge.
    if pd.notna(row.get("VOL_AVG20")) and row["Volume"] > 1.2 * row["VOL_AVG20"]:
        score += 15
        reasons.append("Volume > 1.2x 20-day avg")

    # Above 20-day mean.
    if pd.notna(row.get("CLOSE_20D_MEAN")) and row["Close"] > row["CLOSE_20D_MEAN"]:
        score += 10
        reasons.append("Above 20-day mean price")

    price = float(row["Close"])

    # Proximity to 52-week high (breakout/momentum).
    high_252 = row.get("HIGH_252")
    if pd.notna(high_252) and float(high_252) > 0:
        proximity = price / float(high_252)
        if proximity >= 0.98:
            score += 10
            reasons.append("At/near 52-week high (breakout)")
        elif proximity >= 0.90:
            score += 5
            reasons.append("Within 10% of 52-week high")

    # Not over-extended above EMA20 (avoid chasing).
    ext = row.get("EXT_EMA20")
    if pd.notna(ext) and float(ext) > 0.12:
        score -= 8
        reasons.append(f"⚠ Extended {float(ext)*100:.0f}% above EMA20")

    # Relative strength vs NIFTY (last ~3 months).
    stock_ret = row.get("RET_63")
    bench_ret = row.get("BENCH_RET_63")
    if pd.notna(stock_ret) and pd.notna(bench_ret):
        sr, br = float(stock_ret), float(bench_ret)
        if sr > br + 0.05:
            score += 10
            reasons.append(f"Outperforming NIFTY ({sr*100:.0f}% vs {br*100:.0f}%)")
        elif sr < br - 0.05:
            score -= 5
            reasons.append(f"⚠ Lagging NIFTY ({sr*100:.0f}% vs {br*100:.0f}%)")

    # ------------------------------------------------------------------
    # Breakout / base-structure signals.
    # ------------------------------------------------------------------
    # Pivot-high breakout on volume (Darvas / Minervini classic trigger).
    if bool(row.get("PIVOT_BREAKOUT", False)):
        score += 12
        reasons.append("Pivot-high breakout on 1.5×vol (20d)")

    # Volatility contraction: today's ATR% is in the bottom 20% of last 63d.
    if bool(row.get("VOL_CONTRACTED", False)):
        rank = row.get("ATR_PCT_RANK_63")
        pct = int(float(rank) * 100) if pd.notna(rank) else 0
        score += 8
        reasons.append(f"Volatility contracted (ATR% at {pct}th pctile)")

    # Clean base: 15-40 trading days (~3-8 weeks) since prior 63d high,
    # and drawdown from that high < 25%.
    dsh = row.get("DAYS_SINCE_HIGH_63")
    depth = row.get("BASE_DEPTH")
    if pd.notna(dsh) and pd.notna(depth):
        dsh_v = float(dsh)
        depth_v = float(depth)
        if 15 <= dsh_v <= 40 and 0 <= depth_v <= 0.25:
            score += 10
            reasons.append(f"Clean base ({dsh_v:.0f}d, −{depth_v*100:.0f}%)")

    # ------------------------------------------------------------------
    # Multi-timeframe confirmation (weekly).
    # ------------------------------------------------------------------
    w_rsi = row.get("WEEKLY_RSI")
    w_close = row.get("WEEKLY_CLOSE")
    w_ema20 = row.get("WEEKLY_EMA20")
    w_rising = row.get("WEEKLY_EMA20_RISING")
    if pd.notna(w_rsi) and pd.notna(w_close) and pd.notna(w_ema20):
        if float(w_rsi) > 50 and float(w_close) > float(w_ema20):
            score += 10
            reasons.append(f"Weekly bullish (RSI {float(w_rsi):.0f}, > EMA20)")
    # Weekly EMA20 falling is a strong "no long here" signal -- daily bounces
    # inside a weekly downtrend are the classic bull-trap setup.
    if pd.notna(w_rising) and not bool(w_rising):
        score -= 10
        reasons.append("⚠ Weekly EMA20 falling")

    # ------------------------------------------------------------------
    # RS line at a new 63-day high (Minervini core rule).
    # ------------------------------------------------------------------
    if bool(row.get("RS_NEW_HIGH_63", False)):
        score += 10
        reasons.append("RS line at 63-day high (leader)")

    # ------------------------------------------------------------------
    # Sector RS: caller has tagged this row's symbol as being in one of the
    # top-N sectors by 63d return. Small nudge, since it's a slower signal.
    # ------------------------------------------------------------------
    if bool(row.get("SECTOR_TOP", False)):
        score += 5
        reasons.append("Top-3 sector by 63d RS")

    return max(0, min(100, score)), reasons


def score_row_v2(row: pd.Series) -> tuple[int, list[str]]:
    """
    Evidence-based scoring. Every change below is backed by a sign-STABLE
    result in `output/component_audit_report.md` (147k bars, excess return
    vs the F&O average on the same day, with both halves of the sample agreeing).

    Changes vs v1:
      * overbought RSI penalty      -10 -> 0    (measured +1.61% excess, t=9.8)
      * over-extended penalty        -8 -> 0    (measured +1.99% excess, t=5.3)
      * "healthy" RSI 50-65         +20 -> +5   (measured -0.09%, t=-2.1)
      * RSI 45-50 "recovering"      +10 -> 0    (measured -0.28%, t=-5.1)
      * ADX 20-25 "trend forming"    +8 -> 0    (measured -0.27%, t=-5.5)
      * clean base                  +10 -> 0    (measured -0.39%, t=-9.0)
      * at/near 52-week high        +10 -> +20  (measured +0.67%, t=8.3)
      * RS line at 63d high         +10 -> 0    (measured -0.72%, t=-3.4)

    The penalties are removed rather than flipped into bonuses: reversing them
    would bet the whole score on the momentum regime continuing.
    Unstable components (volume surge, MACD, ADX>25, pivot breakout, weekly
    confirmation) keep their v1 weights -- the data did not justify a change.
    """
    score = 0
    reasons: list[str] = []

    if row["Close"] > row["EMA20"] > row["EMA50"]:
        score += 25
        reasons.append("Uptrend: price > EMA20 > EMA50")

    # The old "healthy zone" bonus was near-worthless and the overbought
    # penalty was actively harmful -- strength persisted instead of reverting.
    rsi = row["RSI"]
    if pd.notna(rsi) and 50 <= rsi <= 65:
        score += 5
        reasons.append(f"RSI in healthy zone ({rsi:.0f})")

    if "MACD_12_26_9" in row and "MACDs_12_26_9" in row:
        m, s = row.get("MACD_12_26_9"), row.get("MACDs_12_26_9")
        if pd.notna(m) and pd.notna(s) and m > s:
            score += 15
            reasons.append("MACD bullish (above signal)")

    adx = row.get("ADX", 0)
    if pd.notna(adx) and adx > 25:
        score += 15
        reasons.append(f"Strong trend (ADX {adx:.0f})")

    if pd.notna(row.get("VOL_AVG20")) and row["Volume"] > 1.2 * row["VOL_AVG20"]:
        score += 15
        reasons.append("Volume > 1.2x 20-day avg")

    if pd.notna(row.get("CLOSE_20D_MEAN")) and row["Close"] > row["CLOSE_20D_MEAN"]:
        score += 10
        reasons.append("Above 20-day mean price")

    price = float(row["Close"])

    # Strongest stable positive in the audit -- weighted up accordingly.
    high_252 = row.get("HIGH_252")
    if pd.notna(high_252) and float(high_252) > 0:
        proximity = price / float(high_252)
        if proximity >= 0.98:
            score += 20
            reasons.append("At/near 52-week high (breakout)")
        elif proximity >= 0.90:
            score += 5
            reasons.append("Within 10% of 52-week high")

    stock_ret = row.get("RET_63")
    bench_ret = row.get("BENCH_RET_63")
    if pd.notna(stock_ret) and pd.notna(bench_ret):
        sr, br = float(stock_ret), float(bench_ret)
        if sr > br + 0.05:
            score += 10
            reasons.append(f"Outperforming NIFTY ({sr*100:.0f}% vs {br*100:.0f}%)")

    if bool(row.get("PIVOT_BREAKOUT", False)):
        score += 12
        reasons.append("Pivot-high breakout on 1.5\u00d7vol (20d)")

    if bool(row.get("VOL_CONTRACTED", False)):
        rank = row.get("ATR_PCT_RANK_63")
        pct = int(float(rank) * 100) if pd.notna(rank) else 0
        score += 8
        reasons.append(f"Volatility contracted (ATR% at {pct}th pctile)")

    w_rsi = row.get("WEEKLY_RSI")
    w_close = row.get("WEEKLY_CLOSE")
    w_ema20 = row.get("WEEKLY_EMA20")
    w_rising = row.get("WEEKLY_EMA20_RISING")
    if pd.notna(w_rsi) and pd.notna(w_close) and pd.notna(w_ema20):
        if float(w_rsi) > 50 and float(w_close) > float(w_ema20):
            score += 10
            reasons.append(f"Weekly bullish (RSI {float(w_rsi):.0f}, > EMA20)")
    if pd.notna(w_rising) and not bool(w_rising):
        score -= 10
        reasons.append("\u26a0 Weekly EMA20 falling")

    if bool(row.get("SECTOR_TOP", False)):
        score += 5
        reasons.append("Top-3 sector by 63d RS")

    return max(0, min(100, score)), reasons


def score_row_bearish(row: pd.Series) -> tuple[int, list[str]]:
    """
    Apply short-side swing scoring rules to one feature row.

    Higher scores mean a cleaner bearish/short swing setup: established
    downtrend, bearish momentum, relative weakness, breakdown structure, and
    enough liquidity/volatility to trade.
    """
    score = 0
    reasons: list[str] = []

    # Bearish trend stack.
    if row["Close"] < row["EMA20"] < row["EMA50"]:
        score += 25
        reasons.append("Downtrend: price < EMA20 < EMA50")

    # Momentum: prefer weak-but-not-extremely-oversold RSI for fresh shorts.
    rsi = row["RSI"]
    if pd.notna(rsi):
        if 35 <= rsi <= 50:
            score += 20
            reasons.append(f"RSI bearish/weak ({rsi:.0f})")
        elif 50 < rsi <= 55:
            score += 10
            reasons.append(f"RSI rolling over ({rsi:.0f})")
        elif rsi < 25:
            score -= 10
            reasons.append(f"⚠ Oversold RSI ({rsi:.0f})")

    # MACD below signal confirms downside momentum.
    if "MACD_12_26_9" in row and "MACDs_12_26_9" in row:
        m, s = row.get("MACD_12_26_9"), row.get("MACDs_12_26_9")
        if pd.notna(m) and pd.notna(s) and m < s:
            score += 15
            reasons.append("MACD bearish (below signal)")

    # Trend strength (direction comes from the trend stack / momentum checks).
    adx = row.get("ADX", 0)
    if pd.notna(adx):
        if adx > 25:
            score += 15
            reasons.append(f"Strong trend (ADX {adx:.0f})")
        elif adx > 20:
            score += 8
            reasons.append(f"Trend forming (ADX {adx:.0f})")

    # Bearish volume confirmation: down day on elevated volume.
    if (
        pd.notna(row.get("VOL_AVG20"))
        and row["Volume"] > 1.2 * row["VOL_AVG20"]
        and row.get("Close") < row.get("Open", row.get("Close"))
    ):
        score += 15
        reasons.append("Distribution volume > 1.2x 20-day avg")

    # Below 20-day mean.
    if pd.notna(row.get("CLOSE_20D_MEAN")) and row["Close"] < row["CLOSE_20D_MEAN"]:
        score += 10
        reasons.append("Below 20-day mean price")

    price = float(row["Close"])

    # Proximity to 52-week low (downside momentum / weakness).
    low_252 = row.get("LOW_252")
    if pd.notna(low_252) and float(low_252) > 0:
        proximity = price / float(low_252)
        if proximity <= 1.02:
            score += 10
            reasons.append("At/near 52-week low (breakdown)")
        elif proximity <= 1.10:
            score += 5
            reasons.append("Within 10% of 52-week low")

    # Avoid chasing extremely stretched shorts far below EMA20.
    ext = row.get("EXT_EMA20")
    if pd.notna(ext) and float(ext) < -0.12:
        score -= 8
        reasons.append(f"⚠ Extended {abs(float(ext))*100:.0f}% below EMA20")

    # Relative weakness vs NIFTY.
    stock_ret = row.get("RET_63")
    bench_ret = row.get("BENCH_RET_63")
    if pd.notna(stock_ret) and pd.notna(bench_ret):
        sr, br = float(stock_ret), float(bench_ret)
        if sr < br - 0.05:
            score += 10
            reasons.append(f"Underperforming NIFTY ({sr*100:.0f}% vs {br*100:.0f}%)")
        elif sr > br + 0.05:
            score -= 5
            reasons.append(f"⚠ Strong vs NIFTY ({sr*100:.0f}% vs {br*100:.0f}%)")

    # Pivot-low breakdown on volume.
    if bool(row.get("PIVOT_BREAKDOWN", False)):
        score += 12
        reasons.append("Pivot-low breakdown on 1.5×vol (20d)")

    # Volatility contraction before expansion lower.
    if bool(row.get("VOL_CONTRACTED", False)):
        rank = row.get("ATR_PCT_RANK_63")
        pct = int(float(rank) * 100) if pd.notna(rank) else 0
        score += 8
        reasons.append(f"Volatility contracted (ATR% at {pct}th pctile)")

    # Weekly confirmation: weak weekly RSI and close below weekly EMA20.
    w_rsi = row.get("WEEKLY_RSI")
    w_close = row.get("WEEKLY_CLOSE")
    w_ema20 = row.get("WEEKLY_EMA20")
    w_rising = row.get("WEEKLY_EMA20_RISING")
    if pd.notna(w_rsi) and pd.notna(w_close) and pd.notna(w_ema20):
        if float(w_rsi) < 50 and float(w_close) < float(w_ema20):
            score += 10
            reasons.append(f"Weekly bearish (RSI {float(w_rsi):.0f}, < EMA20)")
    if pd.notna(w_rising) and bool(w_rising):
        score -= 10
        reasons.append("⚠ Weekly EMA20 rising")

    return max(0, min(100, score)), reasons


# ------------------------------------------------------------ sector helpers
def top_sectors_by_return(
    sector_returns: dict[str, float],
    k: int = 3,
    min_members: int = 0,
    member_counts: dict[str, int] | None = None,
    min_return: float = 0.0,
) -> set[str]:
    """
    Pick the top-K sectors by average return.

    Args:
      sector_returns:  {sector_name: mean_63d_return}. NaN / None entries are
                       ignored.
      k:               how many sectors to return.
      min_members:     require at least this many stocks in a sector before
                       trusting the average (defends against a single flier
                       lifting a sector of one). Pass member_counts to enable.
      member_counts:   {sector_name: n_stocks} optional companion to above.
      min_return:      require sector mean return > this threshold. Default 0
                       (only reward sectors that actually went up over 63d).
                       In a bear tape this may return an empty set -- correct.

    Returns a set of sector names -- membership test is O(1) at scoring time.
    """
    scored = []
    for sec, ret in sector_returns.items():
        if ret is None:
            continue
        try:
            r = float(ret)
        except (TypeError, ValueError):
            continue
        if pd.isna(r):
            continue
        if r <= min_return:
            continue
        if min_members > 0 and member_counts is not None:
            if member_counts.get(sec, 0) < min_members:
                continue
        scored.append((sec, r))
    scored.sort(key=lambda x: x[1], reverse=True)
    return {name for name, _ in scored[:max(0, int(k))]}


