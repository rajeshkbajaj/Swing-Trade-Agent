"""
Walk-forward validation and parameter-sensitivity sweeps.

Why this module exists
----------------------
A single backtest number is a point estimate: if you tune MIN_SCORE / ATR
multiples on a 2-year window, you can easily fit noise. Two cheap diagnostics
catch that:

  1. WALK-FORWARD -- split the lookback into contiguous, non-overlapping
     folds. Run the SAME parameters on each fold and check the metrics stay
     stable (no all-time-highs concentrated in a single quarter, no fold with
     catastrophic drawdown). A robust rule has a low std-dev of expectancy
     across folds and mostly-positive folds.

  2. SENSITIVITY -- sweep MIN_SCORE x ATR-multiple grids and inspect the
     result surface. A robust rule sits on a PLATEAU of "good enough"
     neighbours, not a single spiky peak. Anything that only works at exactly
     MIN_SCORE=72 and dies at 70 / 74 is overfit.

Both live off the same primitive: `backtest.run_universe(universe, params)`,
so results are always consistent with the single-run backtest.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import product
from typing import Iterable

import pandas as pd

import backtest as bt
from backtest import BTParams, Trade


# --------------------------------------------------------------- walk-forward
@dataclass
class Fold:
    idx: int
    date_from: pd.Timestamp
    date_to: pd.Timestamp
    trades: list[Trade]
    summary: dict


def _lookback_span(universe: list[str], lookback_days: int) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """
    Determine the actual date range of the prepared data by looking at the
    first symbol we can prepare. Cheaper than probing every symbol.
    """
    for sym in universe:
        df = bt.prepare_cached(sym, lookback_days=lookback_days)
        if df is not None and len(df) > 30:
            return df.index[0], df.index[-1]
    return None


def walk_forward(universe: list[str], params: BTParams,
                 folds: int = 4, lookback_days: int | None = None,
                 workers: int | None = None) -> list[Fold]:
    """
    Split the lookback into `folds` contiguous windows and run `params` on
    each independently. Returns a list[Fold] with per-fold trades + summary.

    We do NOT re-optimise inside each fold (that would be a full-blown
    walk-forward optimisation and needs a validation split). What we do here
    is the more useful "same rule, different windows" stability test.
    """
    if folds < 2:
        raise ValueError("folds must be >= 2")
    span = _lookback_span(universe, lookback_days or 730)
    if span is None:
        return []
    start, end = span
    total_days = (end - start).days
    fold_days = total_days // folds
    if fold_days < 30:
        raise ValueError(f"lookback {total_days}d too short for {folds} folds")

    results: list[Fold] = []
    for i in range(folds):
        f_from = start + timedelta(days=i * fold_days)
        f_to = start + timedelta(days=(i + 1) * fold_days) if i < folds - 1 else end
        fold_params = replace(params, date_from=f_from, date_to=f_to)
        trades = bt.run_universe(universe, fold_params, workers=workers)
        results.append(Fold(
            idx=i + 1, date_from=f_from, date_to=f_to,
            trades=trades, summary=bt.summarize(trades),
        ))
    return results


def walk_forward_frame(folds_: list[Fold]) -> pd.DataFrame:
    """Turn a list[Fold] into a compact tidy DataFrame for display."""
    rows = []
    for f in folds_:
        s = f.summary
        rows.append({
            "fold": f.idx,
            "from": f.date_from.date().isoformat(),
            "to": f.date_to.date().isoformat(),
            "trades": s.get("trades", 0),
            "win_rate_%": s.get("win_rate_%", 0.0),
            "avg_R": s.get("avg_R", 0.0),
            "total_R": s.get("total_R", 0.0),
            "profit_factor": s.get("profit_factor", 0.0),
            "max_dd_R": s.get("max_drawdown_R", 0.0),
        })
    return pd.DataFrame(rows)


def stability_report(folds_: list[Fold]) -> dict:
    """
    Aggregate consistency metrics across folds. Anything with:
      - `positive_fold_share` >= 0.75
      - `expectancy_std` low relative to `expectancy_mean`
      - `worst_fold_R` not blown out
    is a candidate for live capital. Anything else is fragile.
    """
    df = walk_forward_frame(folds_)
    if df.empty:
        return {"folds": 0}
    exp = df["avg_R"]
    return {
        "folds": int(len(df)),
        "expectancy_mean_R": round(float(exp.mean()), 3),
        "expectancy_std_R": round(float(exp.std(ddof=0)), 3),
        "expectancy_min_R": round(float(exp.min()), 3),
        "expectancy_max_R": round(float(exp.max()), 3),
        "positive_fold_share": round(float((exp > 0).mean()), 2),
        "total_trades": int(df["trades"].sum()),
        "worst_fold_R": round(float(df["total_R"].min()), 2),
        "best_fold_R": round(float(df["total_R"].max()), 2),
    }


# ------------------------------------------------------------- sensitivity
def sensitivity_sweep(universe: list[str], base: BTParams,
                      min_score_grid: Iterable[int] | None = None,
                      sl_mult_grid: Iterable[float] | None = None,
                      tgt_mult_grid: Iterable[float] | None = None,
                      max_hold_grid: Iterable[int] | None = None,
                      workers: int | None = None) -> pd.DataFrame:
    """
    Cartesian sweep over the given grids. Each cell is a full backtest.

    Returns a tidy DataFrame with one row per parameter combination and
    columns: min_score, sl_mult, tgt_mult, max_hold, trades, win_rate_%,
    avg_R, total_R, profit_factor, max_dd_R.

    Interpretation:
      - Look for a PLATEAU where avg_R is positive and stable over a
        neighbourhood of the grid. A single hot cell surrounded by red is
        almost certainly overfit noise.
      - Prefer parameters that keep profit_factor > 1.3 AND trades > 20.
        A "great" profit factor on 5 trades is meaningless.
    """
    min_score_grid = list(min_score_grid) if min_score_grid is not None else [int(base.min_score)]
    sl_mult_grid = list(sl_mult_grid) if sl_mult_grid is not None else [base.sl_atr_mult if base.sl_atr_mult is not None else 1.5]
    tgt_mult_grid = list(tgt_mult_grid) if tgt_mult_grid is not None else [base.tgt_atr_mult if base.tgt_atr_mult is not None else 3.0]
    max_hold_grid = list(max_hold_grid) if max_hold_grid is not None else [int(base.max_hold_days)]

    rows = []
    for ms, sl, tg, mh in product(min_score_grid, sl_mult_grid, tgt_mult_grid, max_hold_grid):
        p = replace(base, min_score=int(ms), sl_atr_mult=float(sl),
                    tgt_atr_mult=float(tg), max_hold_days=int(mh))
        trades = bt.run_universe(universe, p, workers=workers)
        s = bt.summarize(trades)
        rows.append({
            "min_score": int(ms),
            "sl_mult": float(sl),
            "tgt_mult": float(tg),
            "max_hold": int(mh),
            "trades": s.get("trades", 0),
            "win_rate_%": s.get("win_rate_%", 0.0),
            "avg_R": s.get("avg_R", 0.0),
            "total_R": s.get("total_R", 0.0),
            "profit_factor": s.get("profit_factor", 0.0),
            "max_dd_R": s.get("max_drawdown_R", 0.0),
        })
    return pd.DataFrame(rows)

