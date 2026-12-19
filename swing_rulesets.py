"""Alternative long swing-trading rule sets for a fixed holding window (default 20 sessions).

Each rule set turns a daily OHLCV frame into named boolean checks plus a stop price per bar.
A bar is a signal when every check passes. The same checks drive today's verdict and a
backtest on the stock's own history, so the "past hit rate" measures exactly what is shown.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time
from typing import Callable
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import indicators as ind

IST = ZoneInfo("Asia/Kolkata")
HOLD_DAYS = 20
# Holding choices in trading sessions (about 21 per month).
HOLD_OPTIONS = {"20 trading days": 20, "1 month (~21 sessions)": 21,
                "2 months (~42 sessions)": 42, "3 months (~63 sessions)": 63}


def target_r_for(hold: int) -> float:
    """Book at 2R on ~1-month holds; let winners run to 3R on longer holds."""
    return 2.0 if hold <= 21 else 3.0
MIN_TURNOVER_CR = 10.0
MIN_BARS = 260
MAX_RISK_PCT = 12.0
PASS, NEAR, WATCH, NO_DATA = "PASS", "NEAR (1 check short)", "WATCH", "NO DATA"


def _sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n, min_periods=n).mean()


def _common(df: pd.DataFrame, bench: pd.Series | None) -> dict[str, pd.Series]:
    c = df["Close"]
    turnover_cr = (c * df["Volume"]).rolling(20).mean() / 1e7
    checks = {f"Liquid (avg traded value ≥ ₹{MIN_TURNOVER_CR:.0f} cr)": turnover_cr >= MIN_TURNOVER_CR}
    if bench is not None:
        b = bench.reindex(df.index).ffill()
        checks["NIFTY 50 above its 50-day EMA"] = b > ind.ema(b, 50)
        checks["Stronger than NIFTY 50 over 3 months"] = c.pct_change(63) > b.pct_change(63)
    return checks


def minervini(df: pd.DataFrame, bench: pd.Series | None):
    c, h, l, v = df["Close"], df["High"], df["Low"], df["Volume"]
    s50, s150, s200 = _sma(c, 50), _sma(c, 150), _sma(c, 200)
    hi52, lo52 = h.rolling(252, min_periods=200).max(), l.rolling(252, min_periods=200).min()
    a = ind.atr(h, l, c, 14)
    breakout = (c > h.shift(1).rolling(20).max()) & (v >= 1.5 * v.rolling(20).mean())
    checks = {
        "Price above 150 & 200-day SMA": (c > s150) & (c > s200),
        "150-day SMA above 200-day SMA": s150 > s200,
        "200-day SMA rising for a month": s200 > s200.shift(21),
        "50-day SMA above 150-day, price above 50-day": (s50 > s150) & (c > s50),
        "At least 30% above 52-week low": c >= 1.3 * lo52,
        "Within 25% of 52-week high": c >= 0.75 * hi52,
        "Volume breakout above 20-day high in last 3 sessions": breakout.rolling(3).max().fillna(0).astype(bool),
    }
    stop = np.maximum(c - 2.5 * a, c * 0.92)
    return checks, stop


def pullback(df: pd.DataFrame, bench: pd.Series | None):
    c, o, h, l = df["Close"], df["Open"], df["High"], df["Low"]
    e20, e50, e200 = ind.ema(c, 20), ind.ema(c, 50), ind.ema(c, 200)
    a = ind.atr(h, l, c, 14)
    r = ind.rsi(c, 14)
    touched = ((l <= e20 * 1.01) | (l <= e50 * 1.01)).rolling(3).max().fillna(0).astype(bool)
    checks = {
        "Uptrend: price above rising 50-day EMA, 50 above 200": (c > e50) & (e50 > e50.shift(10)) & (e50 > e200),
        "Dipped to 20 or 50-day EMA in last 3 sessions": touched,
        "RSI(14) cooled to 35-55 during the dip": r.rolling(3).min().between(35, 55),
        "Bullish turn: green candle closing above prior high": (c > o) & (c > h.shift(1)),
    }
    stop = np.minimum(l.rolling(5).min() - 0.5 * a, c - 1.5 * a)
    return checks, stop


def momentum52(df: pd.DataFrame, bench: pd.Series | None):
    c, h, l, v = df["Close"], df["High"], df["Low"], df["Volume"]
    e20 = ind.ema(c, 20)
    a = ind.atr(h, l, c, 14)
    dx = ind.adx(h, l, c, 14)
    checks = {
        "Within 5% of 52-week high": c >= 0.95 * h.rolling(252, min_periods=200).max(),
        "Strong trend: ADX(14) ≥ 25 and +DI above -DI": (dx["ADX_14"] >= 25) & (dx["DMP_14"] > dx["DMN_14"]),
        "Volume surge ≥ 1.5x in last 5 sessions": (v / v.rolling(20).mean()).rolling(5).max() >= 1.5,
        "Not stretched: within 3 ATR of 20-day EMA": (c > e20) & (c <= e20 + 3 * a),
    }
    stop = c - 2 * a
    return checks, stop


def weinstein(df: pd.DataFrame, bench: pd.Series | None):
    c, h, l = df["Close"], df["High"], df["Low"]
    wk = df.resample("W-FRI").agg({"High": "max", "Close": "last", "Volume": "sum"}).dropna()
    ma30 = _sma(wk["Close"], 30)
    weekly = pd.DataFrame({
        "above": wk["Close"] > ma30,
        "rising": ma30 > ma30.shift(4),
        "base": (ma30.shift(4) / ma30.shift(14) - 1).abs() <= 0.06,
        "breakout": ((wk["Close"] > wk["High"].shift(1).rolling(10).max())
                     & (wk["Volume"] >= 1.5 * wk["Volume"].shift(1).rolling(10).mean())
                     ).rolling(2).max().fillna(0).astype(bool),
        "ma30": ma30,
    })
    # Weekly bars are labelled with their Friday, so a daily forward-fill only exposes completed weeks.
    daily = weekly.reindex(weekly.index.union(df.index)).ffill().reindex(df.index)
    a = ind.atr(h, l, c, 14)
    checks = {
        "Weekly close above 30-week SMA": daily["above"].fillna(False).astype(bool),
        "30-week SMA turned up (4 weeks)": daily["rising"].fillna(False).astype(bool),
        "Came out of a flat base (30-week SMA moved ≤ 6% over prior 10 weeks)": daily["base"].fillna(False).astype(bool),
        "Weekly breakout above 10-week high on 1.5x volume (last 2 weeks)": daily["breakout"].fillna(False).astype(bool),
    }
    stop = np.maximum(daily["ma30"] * 0.97, c - 3 * a)
    return checks, stop


RULESETS: dict[str, tuple[Callable, str]] = {
    "Minervini Trend Template": (minervini, "Stage-2 leaders: stacked 50/150/200-day SMAs, near 52-week high, "
                                            "fresh volume breakout. Stop 2.5 ATR, max 8%."),
    "Pullback in uptrend": (pullback, "Buy the dip in a healthy trend: price above rising 50 EMA, dips to the "
                                      "20/50 EMA with RSI cooling, then a bullish turn. Stop under the dip."),
    "52-week-high momentum": (momentum52, "Leaders near 52-week highs with a strong ADX trend and volume surge, "
                                          "not over-stretched. Stop 2 ATR."),
    "Weinstein Stage 2": (weinstein, "Weekly breakout from a flat base above a rising 30-week SMA on heavy "
                                     "volume. Stop below the 30-week SMA (max 3 ATR)."),
}


def completed_bars(df: pd.DataFrame, now: datetime | None = None) -> pd.DataFrame:
    """Drop today's still-forming bar during market hours."""
    now = (now or datetime.now(IST)).astimezone(IST)
    if len(df) and df.index[-1].date() == now.date() and now.time() < time(15, 45):
        return df.iloc[:-1]
    return df


def evaluate(df: pd.DataFrame, rule: str, bench: pd.Series | None = None) -> tuple[pd.DataFrame, pd.Series]:
    """Per-bar checks (incl. liquidity / market / RS / risk) and stop for one rule set."""
    fn = RULESETS[rule][0]
    checks, stop = fn(df, bench)
    checks = {**checks, **_common(df, bench)}
    stop = pd.Series(stop, index=df.index)
    risk_pct = (df["Close"] - stop) / df["Close"] * 100
    checks[f"Stop within {MAX_RISK_PCT:.0f}% of price"] = (risk_pct > 0) & (risk_pct <= MAX_RISK_PCT)
    frame = pd.DataFrame({k: pd.Series(v, index=df.index).fillna(False).astype(bool) for k, v in checks.items()})
    return frame, stop


def backtest(df: pd.DataFrame, signal: pd.Series, stop: pd.Series, hold: int = HOLD_DAYS,
             target_r: float = 2.0) -> list[float]:
    """R-multiples of past signals: buy next open, exit at stop, at target_r, or after `hold` sessions.

    Signals are spaced at least `hold` sessions apart; signals without a full window are skipped.
    A day that touches both stop and target counts as a stop (conservative).
    """
    o, h, l, c = (df[k].to_numpy(float) for k in ("Open", "High", "Low", "Close"))
    sig, stp = signal.to_numpy(bool), stop.to_numpy(float)
    out, i, n = [], 0, len(df)
    while i < n:
        if not sig[i] or i + 1 + hold > n or not np.isfinite(stp[i]):
            i += 1
            continue
        entry = o[i + 1]
        risk = entry - stp[i]
        if not np.isfinite(entry) or risk <= 0:
            i += 1
            continue
        target, r = entry + target_r * risk, None
        for j in range(i + 1, i + 1 + hold):
            if l[j] <= stp[i]:
                r = (min(o[j], stp[i]) - entry) / risk if j > i + 1 else -1.0
                break
            if h[j] >= target:
                r = target_r
                break
        out.append(r if r is not None else (c[i + hold] - entry) / risk)
        i += hold
    return out


def analyze(histories: dict[str, pd.DataFrame | None], rule: str, bench: pd.Series | None = None,
            hold: int = HOLD_DAYS) -> pd.DataFrame:
    target_r = target_r_for(hold)
    rows = []
    for symbol, raw in histories.items():
        if raw is None or len(raw) < MIN_BARS:
            rows.append({"Symbol": symbol, "Status": NO_DATA, "Reasons": f"Fewer than {MIN_BARS} daily bars"})
            continue
        checks, stop = evaluate(raw, rule, bench)
        last = checks.iloc[-1]
        failed = [k for k, ok in last.items() if not ok]
        trades = backtest(raw, checks.all(axis=1), stop, hold, target_r)
        entry, sl = float(raw["Close"].iloc[-1]), float(stop.iloc[-1])
        risk = entry - sl if np.isfinite(sl) and entry > sl else np.nan
        rows.append({
            "Symbol": symbol,
            "Status": PASS if not failed else NEAR if len(failed) == 1 else WATCH,
            "Checks passed": f"{len(last) - len(failed)}/{len(last)}",
            "_score": (len(last) - len(failed)) / len(last),
            "Signal date": raw.index[-1].date().isoformat(),
            "Exit by (approx)": (raw.index[-1] + pd.offsets.BDay(hold)).date().isoformat(),
            "Entry": entry,
            "Stop": sl if np.isfinite(risk) else np.nan,
            "Risk %": risk / entry * 100 if np.isfinite(risk) else np.nan,
            "Target 2R": entry + 2 * risk if np.isfinite(risk) else np.nan,
            "Target 3R": entry + 3 * risk if np.isfinite(risk) else np.nan,
            "Past signals": len(trades),
            "Target hit rate %": (sum(t >= target_r for t in trades) / len(trades) * 100) if trades else np.nan,
            "Avg R": float(np.mean(trades)) if trades else np.nan,
            "_trades": trades,
            "Reasons": "All checks pass" if not failed else "; ".join(failed),
        })
    table = pd.DataFrame(rows)
    if table.empty:
        return table
    order = {PASS: 0, NEAR: 1, WATCH: 2, NO_DATA: 3}
    table["_rank"] = table["Status"].map(order)
    sort = ["_rank", "_score", "Avg R"] if "_score" in table else ["_rank"]
    table = table.sort_values(sort, ascending=[True, False, False][:len(sort)], na_position="last")
    return table.drop(columns=["_rank"]).reset_index(drop=True)


def pooled_summary(table: pd.DataFrame, target_r: float = 2.0) -> dict:
    trades = [t for ts in table.get("_trades", pd.Series(dtype=object)).dropna() for t in ts]
    if not trades:
        return {"trades": 0, "hit_rate": np.nan, "win_rate": np.nan, "avg_r": np.nan}
    return {"trades": len(trades), "hit_rate": sum(t >= target_r for t in trades) / len(trades) * 100,
            "win_rate": sum(t > 0 for t in trades) / len(trades) * 100, "avg_r": float(np.mean(trades))}


def fetch_histories(symbols: list[str], now: datetime | None = None,
                    progress: Callable[[int, int, str], None] | None = None,
                    ) -> tuple[dict[str, pd.DataFrame | None], pd.Series | None]:
    """Download ~3 years of daily bars from Yahoo Finance (same source as section 3)."""
    from call_analysis import _bench, _download

    out: dict[str, pd.DataFrame | None] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {s: pool.submit(_download, s, "3y") for s in symbols}
        for k, (s, fut) in enumerate(futures.items(), 1):
            df = fut.result()
            out[s] = completed_bars(df, now) if df is not None else None
            if progress:
                progress(k, len(symbols), f"Downloaded {s}")
    bench = _bench()
    if bench is not None:
        bench = completed_bars(bench.to_frame("Close"), now)["Close"]
    return out, bench
