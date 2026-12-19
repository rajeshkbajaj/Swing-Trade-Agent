#!/usr/bin/env python3
"""
Quick stock scorer for analyzing telegram-provided picks.
Ranks the top 10 bullish and top 10 bearish swing-trade candidates.

Usage:
    python quick_score.py                      # Score example stocks
    python quick_score.py GVT&D,SUPREMEIND     # Score specific symbols
"""

import sys

import pandas as pd
import yfinance as yf

import indicators as ta
from diagnostics import exception_summary, log_exception

# Symbols to score (default: your Telegram picks)
# Tickers verified against Yahoo by company name. The previous list had 8 of 16
# symbols returning no data, so half the default watchlist was silently skipped.
DEFAULT_SYMBOLS = [
    "GVT&D",      # GE Vernova T&D India (was GVTD - no data)
    "SUPREMEIND",
    "DRREDDY",
    "KAYNES",     # Kaynes Technology India (was KAYNESTEC - no data)
    "INDORAMA",
    "MANINDS",    # Man Industries India (was MANIND - no data)
    "SAKAR",      # Sakar Healthcare (was SAKARHEALTH - no data)
    "AHCL",       # Anlon Healthcare (was ANLO - no data)
    "COLPAL",     # Colgate-Palmolive India
    "LODHA",      # Macrotech Developers
    "SYRMA",      # Syrma SGS Technology
    "VENUSREM",   # Venus Remedies
    "TDPOWERSYS",  # TD Power Systems (was TDPOWER - no data)
    "PAYTM",
    # Dropped - could not be resolved to a listed NSE ticker:
    #   INDOMIN   (no match; SANDUMA is Sandur Manganese, a different company)
    #   TEMPINST  (no match; TIIL is Technocraft Industries, a different company)
]

def download_data(symbol: str) -> pd.DataFrame | None:
    """Download 6 months of daily OHLCV from Yahoo Finance."""
    try:
        df = yf.download(
            f"{symbol}.NS",
            period="6mo",
            interval="1d",
            progress=False,
            auto_adjust=False
        )
        if df is None or df.empty or len(df) < 60:
            return None
        # Flatten MultiIndex if needed
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        return df
    except Exception as e:
        log_path = log_exception(f"Quick score download {symbol}", e)
        print(f"  [ERR] Error downloading {symbol}: {exception_summary(e)}")
        print(f"     Full traceback saved to {log_path}")
        return None


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Compute all needed technical indicators."""
    df = df.copy()

    # Trend
    df["EMA20"] = ta.ema(df["Close"], length=20)
    df["EMA50"] = ta.ema(df["Close"], length=50)
    df["RSI"] = ta.rsi(df["Close"], length=14)

    # Trend strength
    adx_df = ta.adx(df["High"], df["Low"], df["Close"], length=14)
    df["ADX"] = adx_df["ADX_14"] if adx_df is not None else 0.0

    # Volatility
    df["ATR"] = ta.atr(df["High"], df["Low"], df["Close"], length=14)
    df["ATR_PCT"] = df["ATR"] / df["Close"]

    # Momentum
    macd_df = ta.macd(df["Close"])
    if macd_df is not None:
        df = df.join(macd_df)

    # Volume
    # Baseline must EXCLUDE the current bar, otherwise today's volume is being
    # compared against an average that already contains it, which damps the ratio
    # and systematically under-detects genuine volume surges.
    df["VOL_AVG20"] = df["Volume"].shift(1).rolling(20).mean()
    df["VOL_RATIO"] = df["Volume"] / df["VOL_AVG20"]
    df["CLOSE_20D_MEAN"] = df["Close"].rolling(20).mean()

    # 52-week high
    df["HIGH_252"] = df["High"].rolling(252, min_periods=20).max()
    df["LOW_252"] = df["Low"].rolling(252, min_periods=20).min()

    # Extended check
    df["EXT_EMA20"] = (df["Close"] - df["EMA20"]) / df["EMA20"]

    # Turnover for quality gate
    df["TURNOVER20"] = (df["Close"] * df["Volume"]).rolling(20).mean()

    # Volume-confirmed pivot breakout / breakdown.
    # Pivot levels use shift(1) so the current bar is compared against the prior
    # 20-bar range rather than against a range that already includes itself.
    df["PIVOT_HIGH_20"] = df["High"].shift(1).rolling(20).max()
    df["PIVOT_LOW_20"] = df["Low"].shift(1).rolling(20).min()
    df["PIVOT_BREAKOUT"] = (
        (df["Close"] > df["PIVOT_HIGH_20"]) & (df["Volume"] > 1.5 * df["VOL_AVG20"])
    )
    df["PIVOT_BREAKDOWN"] = (
        (df["Close"] < df["PIVOT_LOW_20"]) & (df["Volume"] > 1.5 * df["VOL_AVG20"])
    )


    # --- Weekly confirmation (was referenced by the scorers but never computed) ---
    weekly = df[["Open", "High", "Low", "Close", "Volume"]].resample("W-FRI").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    ).dropna()
    if len(weekly) >= 3:
        w_ema20 = ta.ema(weekly["Close"], length=20)
        w_rsi = ta.rsi(weekly["Close"], length=14)
        weekly_feats = pd.DataFrame(
            {
                "WEEKLY_CLOSE": weekly["Close"],
                "WEEKLY_EMA20": w_ema20,
                "WEEKLY_RSI": w_rsi,
                "WEEKLY_EMA20_RISING": w_ema20 > w_ema20.shift(1),
            }
        )
        # Align weekly values onto the daily index without look-ahead.
        df = df.join(weekly_feats.reindex(df.index, method="ffill"))

    return df


def score_stock(df: pd.DataFrame) -> tuple[int, list[str]]:
    """
    Telegram-analyst style quick-score.

    This follows the evidence-backed rules that performed best in the channel
    study and the v2 scoring audit:
      - trend quality > EMA20 > EMA50
      - rising trend strength / 52w high proximity / above 20d mean
      - bullish weekly confirmation
      - volume surge / MACD bullish
      - no negative penalty for overbought or extended names (data showed they
        are positive, not negative, in the sample)

    Keeps the same public API as the old quick scorer.
    """
    score = 0
    reasons = []

    if df is None or df.empty or len(df) < 60:
        return 0, ["Insufficient data"]

    last = df.iloc[-1]
    price = float(last["Close"])

    # --- trend / momentum ---
    if last["Close"] > last["EMA20"] > last["EMA50"]:
        score += 25
        reasons.append("[OK] Uptrend (price > EMA20 > EMA50)")

    rsi = last["RSI"]
    if pd.notna(rsi):
        if 50 <= rsi <= 65:
            score += 5
            reasons.append(f"[OK] RSI healthy ({rsi:.0f})")
        elif rsi > 75:
            score += 0
            reasons.append(f"[OK] RSI still strong ({rsi:.0f})")

    if "MACD_12_26_9" in last.index and "MACDs_12_26_9" in last.index:
        m, s = last.get("MACD_12_26_9"), last.get("MACDs_12_26_9")
        if pd.notna(m) and pd.notna(s) and m > s:
            score += 15
            reasons.append("[OK] MACD bullish")

    adx = last.get("ADX", 0)
    uptrend = bool(last["Close"] > last["EMA20"] > last["EMA50"])
    if pd.notna(adx) and uptrend:
        # ADX is direction-agnostic, so only credit trend strength when the
        # trend is actually up. Otherwise a strong DOWNtrend scored bullish points.
        if adx > 25:
            score += 15
            reasons.append(f"[OK] Strong trend (ADX {adx:.0f})")
        elif adx > 20:
            score += 8
            reasons.append(f"[OK] Trend forming (ADX {adx:.0f})")

    vol_avg = last.get("VOL_AVG20")
    if pd.notna(vol_avg) and vol_avg > 0 and last["Volume"] > 1.2 * vol_avg:
        score += 15
        reasons.append("[OK] Volume surge")

    # Volume-confirmed breakout above the prior 20-bar high. This is a stronger
    # signal than a bare volume surge, so it earns points on top of it.
    if bool(last.get("PIVOT_BREAKOUT", False)):
        score += 15
        pivot = last.get("PIVOT_HIGH_20")
        pivot_txt = f" above Rs{float(pivot):.0f}" if pd.notna(pivot) else ""
        reasons.append(f"[OK] Volume-confirmed breakout{pivot_txt}")


    close_mean = last.get("CLOSE_20D_MEAN")
    if pd.notna(close_mean) and last["Close"] > close_mean:
        score += 10
        reasons.append("[OK] Above 20-day mean")

    # 52-week high proximity is one of the few stable positives in the data
    high_252 = last.get("HIGH_252")
    if pd.notna(high_252) and float(high_252) > 0:
        proximity = price / float(high_252)
        if proximity >= 0.98:
            score += 20
            reasons.append("[OK] At/near 52-week high")
        elif proximity >= 0.90:
            score += 5
            reasons.append("[OK] Within 10% of 52-week high")

    # Weekly confirmation from the analyst strategy
    w_rsi = last.get("WEEKLY_RSI")
    w_close = last.get("WEEKLY_CLOSE")
    w_ema20 = last.get("WEEKLY_EMA20")
    w_rising = last.get("WEEKLY_EMA20_RISING")
    if pd.notna(w_rsi) and pd.notna(w_close) and pd.notna(w_ema20):
        if float(w_rsi) > 50 and float(w_close) > float(w_ema20):
            score += 10
            reasons.append(f"[OK] Weekly bullish (RSI {float(w_rsi):.0f}, > EMA20)")
    if pd.notna(w_rising) and not bool(w_rising):
        score -= 10
        reasons.append("[WARN] Weekly EMA20 falling")

    # Use the same flow as the Telegram analyst: avoid low-quality names by
    # requiring minimum turnover and a reasonable ATR range.
    turnover = float(last.get("TURNOVER20", 0) or 0)
    turnover_cr = turnover / 1e7
    gates_pass = []
    if price < 50:
        gates_pass.append(f"[FAIL] Price Rs{price:.0f} < Rs50")
    else:
        gates_pass.append(f"[OK] Price OK (Rs{price:.0f})")

    if turnover < (5.0 * 1e7):
        gates_pass.append(f"[FAIL] Turnover Rs{turnover_cr:.1f}cr < Rs5cr")
    else:
        gates_pass.append(f"[OK] Turnover OK (Rs{turnover_cr:.1f}cr)")

    atr_pct = float(last.get("ATR_PCT", 0) or 0)
    if atr_pct < 0.015:
        gates_pass.append(f"[FAIL] ATR% {atr_pct * 100:.1f}% too low")
    elif atr_pct > 0.10:
        gates_pass.append(f"[FAIL] ATR% {atr_pct * 100:.1f}% too high")
    else:
        gates_pass.append(f"[OK] ATR% OK ({atr_pct * 100:.1f}%)")

    # R:R block stays similar to the old quick scorer
    atr = float(last.get("ATR", 0) or 0)
    if atr > 0:
        stop_loss = price - 1.5 * atr
        target = price + 3.0 * atr
        risk = price - stop_loss
        reward = target - price
        rr = reward / risk if risk > 0 else 0
        reasons.append(f"Entry: Rs{price:.0f} | SL: Rs{stop_loss:.0f} | TGT: Rs{target:.0f} | R:R 1:{rr:.1f}")

    # Quality gates are hard filters: a name that fails them is not tradable,
    # so it must not keep a high technical score.
    if any(g.startswith("[FAIL]") for g in gates_pass):
        score = 0
        reasons.append("[WARN] Disqualified by quality gates")

    score = max(0, min(100, score))
    return score, reasons + gates_pass


def score_stock_bearish(df: pd.DataFrame) -> tuple[int, list[str]]:
    """Telegram analyst-style bearish scorer.

    Mirrors the bullish logic, but for weak / breakdown / distribution setups.
    """
    score = 0
    reasons = []

    if df is None or df.empty or len(df) < 60:
        return 0, ["Insufficient data"]

    last = df.iloc[-1]
    price = float(last["Close"])

    if last["Close"] < last["EMA20"] < last["EMA50"]:
        score += 25
        reasons.append("[OK] Downtrend (price < EMA20 < EMA50)")

    rsi = last["RSI"]
    if pd.notna(rsi):
        if 35 <= rsi <= 50:
            score += 5
            reasons.append(f"[OK] RSI weak ({rsi:.0f})")
        elif rsi < 25:
            score += 0
            reasons.append(f"[OK] RSI still weak ({rsi:.0f})")

    if "MACD_12_26_9" in last.index and "MACDs_12_26_9" in last.index:
        m, s = last.get("MACD_12_26_9"), last.get("MACDs_12_26_9")
        if pd.notna(m) and pd.notna(s) and m < s:
            score += 15
            reasons.append("[OK] MACD bearish")

    adx = last.get("ADX", 0)
    if pd.notna(adx):
        if adx > 25:
            score += 15
            reasons.append(f"[OK] Strong downtrend (ADX {adx:.0f})")
        elif adx > 20:
            score += 8
            reasons.append(f"[OK] Breakdown trend forming (ADX {adx:.0f})")

    vol_avg = last.get("VOL_AVG20")
    if pd.notna(vol_avg) and vol_avg > 0 and last["Volume"] > 1.2 * vol_avg and last["Close"] < last["Open"]:
        score += 15
        reasons.append("[OK] Distribution volume")

    # Mirror of the bullish breakout: volume-confirmed break of the prior
    # 20-bar low.
    if bool(last.get("PIVOT_BREAKDOWN", False)):
        score += 15
        pivot = last.get("PIVOT_LOW_20")
        pivot_txt = f" below Rs{float(pivot):.0f}" if pd.notna(pivot) else ""
        reasons.append(f"[OK] Volume-confirmed breakdown{pivot_txt}")


    close_mean = last.get("CLOSE_20D_MEAN")
    if pd.notna(close_mean) and last["Close"] < close_mean:
        score += 10
        reasons.append("[OK] Below 20-day mean")

    low_252 = last.get("LOW_252")
    if pd.notna(low_252) and float(low_252) > 0:
        proximity = price / float(low_252)
        if proximity <= 1.02:
            score += 20
            reasons.append("[OK] At/near 52-week low")
        elif proximity <= 1.10:
            score += 5
            reasons.append("[OK] Within 10% of 52-week low")

    w_rsi = last.get("WEEKLY_RSI")
    w_close = last.get("WEEKLY_CLOSE")
    w_ema20 = last.get("WEEKLY_EMA20")
    w_rising = last.get("WEEKLY_EMA20_RISING")
    if pd.notna(w_rsi) and pd.notna(w_close) and pd.notna(w_ema20):
        if float(w_rsi) < 50 and float(w_close) < float(w_ema20):
            score += 10
            reasons.append(f"[OK] Weekly bearish (RSI {float(w_rsi):.0f}, < EMA20)")
    if pd.notna(w_rising) and bool(w_rising):
        score -= 10
        reasons.append("[WARN] Weekly EMA20 rising")

    turnover = float(last.get("TURNOVER20", 0) or 0)
    turnover_cr = turnover / 1e7
    gates_pass = []
    if price < 50:
        gates_pass.append(f"[FAIL] Price Rs{price:.0f} < Rs50")
    else:
        gates_pass.append(f"[OK] Price OK (Rs{price:.0f})")

    if turnover < (5.0 * 1e7):
        gates_pass.append(f"[FAIL] Turnover Rs{turnover_cr:.1f}cr < Rs5cr")
    else:
        gates_pass.append(f"[OK] Turnover OK (Rs{turnover_cr:.1f}cr)")

    atr_pct = float(last.get("ATR_PCT", 0) or 0)
    if atr_pct < 0.015:
        gates_pass.append(f"[FAIL] ATR% {atr_pct * 100:.1f}% too low")
    elif atr_pct > 0.10:
        gates_pass.append(f"[FAIL] ATR% {atr_pct * 100:.1f}% too high")
    else:
        gates_pass.append(f"[OK] ATR% OK ({atr_pct * 100:.1f}%)")

    atr = float(last.get("ATR", 0) or 0)
    if atr > 0:
        stop_loss = price + 1.5 * atr
        target = max(0.0, price - 3.0 * atr)
        risk = stop_loss - price
        reward = price - target
        rr = reward / risk if risk > 0 else 0
        reasons.append(f"Short: Rs{price:.0f} | SL: Rs{stop_loss:.0f} | TGT: Rs{target:.0f} | R:R 1:{rr:.1f}")

    # Same hard filter as the bullish side, so CE and PE stay symmetric.
    if any(g.startswith("[FAIL]") for g in gates_pass):
        score = 0
        reasons.append("[WARN] Disqualified by quality gates")

    score = max(0, min(100, score))
    return score, reasons + gates_pass


def main():
    symbols = DEFAULT_SYMBOLS

    # Allow override from command line
    if len(sys.argv) > 1:
        symbols = sys.argv[1].split(",")
        symbols = [s.strip().upper() for s in symbols]

    print("=" * 80)
    print("SWING-TRADE TOP 10 BULLISH + TOP 10 BEARISH".center(80))
    print("=" * 80)
    print()

    bullish_results = []
    bearish_results = []
    partial_bar_warned = False

    for symbol in symbols:
        print(f"Scoring {symbol}...", end=" ", flush=True)

        df = download_data(symbol)
        if df is None:
            print("[NO DATA]")
            continue

        df = compute_indicators(df)

        # Volume checks are unreliable on a live, incomplete session: the bar
        # holds only part of the day's volume, so a real surge looks flat.
        if not partial_bar_warned:
            last_bar = df.index[-1].date()
            if last_bar >= pd.Timestamp.now().normalize().date():
                print()
                print("[WARN] Last bar is today and may be an incomplete session.")
                print("       Volume-based signals can be understated until close.")
                print(f"Scoring {symbol}...", end=" ", flush=True)
            partial_bar_warned = True

        score, reasons = score_stock(df)
        bear_score, bear_reasons = score_stock_bearish(df)

        vol_ratio = df.iloc[-1].get("VOL_RATIO")
        vol_txt = f" | Vol x{float(vol_ratio):.2f}" if pd.notna(vol_ratio) else ""
        print(f"[OK] Bull: {score} | Bear: {bear_score}{vol_txt}")
        bullish_results.append((symbol, score, reasons))
        bearish_results.append((symbol, bear_score, bear_reasons))

    bullish_results = sorted(bullish_results, key=lambda x: x[1], reverse=True)
    bearish_results = sorted(bearish_results, key=lambda x: x[1], reverse=True)

    # Only show names that are actually candidates. Without this the list just
    # pads with low scores, so a clearly bearish stock still appeared under CE.
    MIN_SCORE = 40
    ce_calls = [r for r in bullish_results if r[1] >= MIN_SCORE][:5]
    pe_calls = [r for r in bearish_results if r[1] >= MIN_SCORE][:5]

    print()
    print("=" * 80)
    print("TOP 5 CE CALLS".center(80))
    print("=" * 80)
    print()

    if ce_calls:
        for symbol, score, reasons in ce_calls:
            confidence = "HIGH" if score >= 80 else "MEDIUM" if score >= 60 else "LOW"
            print(f"{symbol:15}  {score:3d}/100   {confidence}")
    else:
        print(f"No bullish candidates scoring >= {MIN_SCORE}.")

    print()
    print("=" * 80)
    print("TOP 5 PE CALLS".center(80))
    print("=" * 80)
    print()

    if pe_calls:
        for symbol, score, reasons in pe_calls:
            confidence = "HIGH" if score >= 80 else "MEDIUM" if score >= 60 else "LOW"
            print(f"{symbol:15}  {score:3d}/100   {confidence}")
    else:
        print(f"No bearish candidates scoring >= {MIN_SCORE}.")

    print()
    print("=" * 80)
    print("INTERPRETATION")
    print(f"Only setups scoring >= {MIN_SCORE} are listed.")
    print("HIGH   = 80+  |  MEDIUM = 60-79  |  LOW = <60")
    print("=" * 80)


if __name__ == "__main__":
    main()
