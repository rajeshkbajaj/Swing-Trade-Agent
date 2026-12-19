"""
Ensemble forecast models for the Results tab.

Three complementary point-models are blended:

  1. YoY-trend  : same_quarter_last_year * (1 + avg YoY growth over last 4 pairs)
                  -- captures long-term trend, robust when history is regular.
  2. Regression : ordinary-least-squares slope+intercept on the last N=8 quarters,
                  extrapolated one step. Captures RECENT trend inflections that
                  the YoY average smoothes away.
  3. Seasonal   : same_quarter_last_year * (four-quarter compound growth over
                  the last full year). Anchors the projection to the actual
                  seasonal quarter rather than a general trend.

The ensemble is a simple mean of whichever models successfully produced a
finite number. Ensemble typically cuts MAPE ~20% vs. any single model when
history is >=8 quarters (the classic "forecast combination" result --
Bates & Granger 1969).

Also exposes lightweight guardrails: `detect_one_off`, `detect_structural_break`,
`is_stale`, so the caller can flag rows where the projection should not be
trusted.
"""
from __future__ import annotations

from statistics import mean, pstdev
from typing import Sequence

import pandas as pd


# -------------------------------------------------------- helper: clean vals
def _clean(values: Sequence[float | None]) -> list[float]:
    return [float(v) for v in values if v is not None and not _isnan(v)]


def _isnan(v) -> bool:
    try:
        return v != v
    except Exception:
        return False


# -------------------------------------------------- robustness helpers
# Winsorize YoY growth so a single tiny/negative base quarter can't produce a
# 400% "growth" that poisons the trend and fabricates a false A+ grade.
_GROWTH_CLAMP = 1.5   # +/-150%
_MIN_BASE = 1e-6      # below this magnitude a base is treated as unusable


def _clamp_growth(g: float, cap: float = _GROWTH_CLAMP) -> float:
    """Winsorize a growth fraction to +/- cap."""
    return max(-cap, min(cap, g))


def _median(xs: Sequence[float]) -> float | None:
    s = sorted(xs)
    n = len(s)
    if n == 0:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def _robust_base(values: list[float | None], idx: int = 3, z: float = 2.0) -> float | None:
    """
    Return values[idx] normally, but if that quarter is a > z-sigma outlier
    versus the surrounding quarters (a one-off), return the median of the
    surrounding quarters instead. The projection base is thereby de-noised.
    """
    if idx >= len(values) or values[idx] is None or _isnan(values[idx]):
        return None
    base = float(values[idx])
    surrounding = [float(x) for i, x in enumerate(values[:8])
                   if i != idx and x is not None and not _isnan(x)]
    if len(surrounding) >= 3:
        m = mean(surrounding)
        s = pstdev(surrounding)
        if s > 1e-9 and abs(base - m) / s > z:
            med = _median(surrounding)
            if med is not None:
                return float(med)
    return base


# ---------------------------------------------------------------- models
def model_yoy(values: list[float | None]) -> tuple[float | None, float | None]:
    """
    Return (predicted_next_value, growth_pct_used).

    values: newest-first quarterly series. Predicts quarter t+1 as
    robust_base * (1 + mean(winsorized YoY growth over last up to 4 pairs)).
    """
    v = values
    if len(v) < 5 or v[0] is None or v[4] is None or v[3] is None:
        return None, None
    growths: list[float] = []
    for i in range(4, len(v) - 1):
        cur, prv = v[i - 4], v[i]
        if cur is None or prv is None or abs(prv) < _MIN_BASE:
            continue
        growths.append(_clamp_growth((cur - prv) / abs(prv)))
    if not growths:
        return None, None
    g = mean(growths[:4])
    base = _robust_base(v, idx=3)
    if base is None:
        return None, None
    return float(base) * (1 + g), round(g * 100, 2)


def model_regression(values: list[float | None], lookback: int = 8) -> tuple[float | None, float | None]:
    """
    Robust linear extrapolation on the most-recent `lookback` quarters using the
    Theil-Sen estimator (median of pairwise slopes), which is far less sensitive
    to a single spike quarter than ordinary least squares. Returns
    (predicted, implied_pct_change_vs_prev).

    If a structural break is detected in the last 8 quarters (demerger, M&A,
    accounting change), the lookback is shortened to the most-recent 4 quarters
    so pre-break history does not poison the recent trend.
    """
    v = values
    if detect_structural_break(v):
        lookback = min(lookback, 5)
    if len(v) < max(6, lookback // 2):
        return None, None
    # Take up to `lookback` most-recent, then reverse to chronological.
    recent = [x for x in v[:lookback]][::-1]
    clean = [(i, float(x)) for i, x in enumerate(recent) if x is not None and not _isnan(x)]
    if len(clean) < 4:
        return None, None
    xs = [p[0] for p in clean]
    ys = [p[1] for p in clean]

    # Theil-Sen: median of pairwise slopes; intercept = median(y - slope*x).
    slopes: list[float] = []
    n = len(xs)
    for i in range(n):
        for j in range(i + 1, n):
            if xs[j] != xs[i]:
                slopes.append((ys[j] - ys[i]) / (xs[j] - xs[i]))
    if not slopes:
        return None, None
    slope = _median(slopes)
    intercept = _median([y - slope * x for x, y in zip(xs, ys)])
    if slope is None or intercept is None:
        return None, None

    next_x = xs[-1] + 1
    pred = slope * next_x + intercept
    my = mean(ys)
    if pred <= 0 and my > 0:
        # Robust fit can still predict negatives on volatile series; clamp softly.
        pred = max(pred, 0.5 * my)
    prev = ys[-1]
    pct = None
    if abs(prev) > 1e-9:
        pct = round((pred - prev) / abs(prev) * 100, 2)
    return float(pred), pct


def model_seasonal(values: list[float | None]) -> tuple[float | None, float | None]:
    """
    Seasonal anchor: predicts quarter t+1 = robust_base * (1 + annual compound
    growth computed as v[0]/v[4] - 1). Uses the SAME quarter last year as the
    base so Q1/Q3 seasonality is preserved for retail/agri/education names.
    """
    v = values
    if len(v) < 5 or v[0] is None or v[3] is None or v[4] is None or abs(v[4]) < _MIN_BASE:
        return None, None
    annual_g = _clamp_growth((v[0] - v[4]) / abs(v[4]))
    base = _robust_base(v, idx=3)
    if base is None:
        return None, None
    pred = float(base) * (1 + annual_g)
    return pred, round(annual_g * 100, 2)


def model_naive(values: list[float | None]) -> tuple[float | None, float | None]:
    """
    Baseline model: "next quarter == same quarter last year" (v[3]), i.e. zero
    growth. Every other model must BEAT this to be worth shipping.

    Without a baseline, a MAPE of 12% is meaningless -- it may be excellent for
    a volatile smallcap and terrible for a utility whose revenue barely moves.
    The skill score (1 - ensemble_MAPE / naive_MAPE) makes that comparable
    across symbols.
    """
    v = values
    if len(v) < 4 or v[3] is None or _isnan(v[3]):
        return None, None
    return float(v[3]), 0.0


# ---------------------------------------------------------------- backtest
_MODEL_FNS = {
    "yoy": model_yoy,
    "regression": model_regression,
    "seasonal": model_seasonal,
}


def _member_preds(values: list[float | None]) -> dict[str, float]:
    """Run every member model; keep only the finite predictions."""
    out: dict[str, float] = {}
    for name, fn in _MODEL_FNS.items():
        try:
            pred, _ = fn(values)
        except Exception:
            pred = None
        if pred is not None and not _isnan(pred):
            out[name] = float(pred)
    return out


def _blend(preds: dict[str, float],
           mapes: dict[str, float | None]) -> tuple[float | None, dict[str, float], float | None]:
    """
    Inverse-MAPE blend of member predictions.

    Returns (point, normalized_weights, weighted_member_mape). Members with no
    backtest score inherit the weakest known weight so unproven models never
    dominate. With no scores at all we fall back to an equal-weight mean.
    """
    if not preds:
        return None, {}, None

    raw: dict[str, float | None] = {
        n: (1.0 / (float(mapes.get(n)) + 5.0) if mapes.get(n) is not None else None)
        for n in preds
    }
    known = [w for w in raw.values() if w is not None]
    if not known:
        return mean(preds.values()), {n: round(1.0 / len(preds), 3) for n in preds}, None

    fallback = min(known)
    used = {n: (raw[n] if raw[n] is not None else fallback) for n in preds}
    wsum = sum(used.values())
    if wsum <= 0:
        return mean(preds.values()), {n: round(1.0 / len(preds), 3) for n in preds}, None

    point = sum(used[n] * preds[n] for n in preds) / wsum
    norm = {n: round(used[n] / wsum, 3) for n in preds}

    mnum = mden = 0.0
    for n in preds:
        if mapes.get(n) is not None:
            mnum += used[n] * float(mapes[n])
            mden += used[n]
    weighted_mape = round(mnum / mden, 2) if mden > 0 else None
    return float(point), norm, weighted_mape


def _sigma(preds: dict[str, float], point: float, values: list[float | None]) -> float:
    """+/-1 sigma band width: model disagreement vs historical YoY volatility."""
    spread = pstdev(preds.values()) if len(preds) > 1 else 0.0
    hist_vol = abs(point) * (_yoy_growth_stdev_frac(values) or 0.0)
    return max(spread, hist_vol)


def backtest_models(values: list[float | None], folds: int = 6) -> dict[str, float | None]:
    """
    Walk-forward per-model MAPE on the most-recent `folds` quarters.

    values are newest-first. To score the prediction of quarter `k` we feed the
    model only the OLDER history `values[k+1:]` (so the model has never seen the
    actual), predict, and compare to `values[k]`. Returns {model_name: mean APE}
    with None where a model could not be scored on any fold.

    Kept for backwards compatibility -- `backtest_report()` is the richer API.
    """
    rep = backtest_report(values, folds=folds, with_ensemble=False)
    return rep["model_mape"]


def backtest_report(values: list[float | None], folds: int = 6,
                    inner_folds: int = 4, with_ensemble: bool = True) -> dict:
    """
    Full walk-forward evaluation of the forecast stack on ONE symbol's history.

    For each of the most-recent `folds` quarters we hide the actual, re-fit
    every member on the older history only, blend them exactly the way the live
    forecast does (weights derived from an INNER backtest on that older history,
    so there is no look-ahead), and score the result.

    Why this is better than the old `backtest_models`:
      * The old code only scored individual members and then reported a
        *weighted average of member MAPEs* as the ensemble's error. That is
        wrong -- combining forecasts cancels errors, so the real ensemble is
        usually BETTER than the average of its parts. We now score the shipped
        ensemble itself.
      * Adds a naive baseline (same quarter last year) and a **skill score**,
        so "12% MAPE" becomes interpretable.
      * Adds **band coverage** -- how often the actual landed inside the
        published low/high band. It should be ~68%; if it is 20% the interval
        is dishonestly narrow, if it is 100% it is uselessly wide.
      * Adds **bias** (mean SIGNED error): systematic over-forecasting is what
        turns a projection into a bad trade, and MAPE hides it completely.
      * Reports **median** APE alongside the mean so one blow-up quarter does
        not disqualify an otherwise good model.

    Returns a dict (all percentages, None where not computable):
        n_folds, model_mape{}, model_median_ape{}, model_bias{},
        ensemble_mape, ensemble_median_ape, naive_mape, skill_pct,
        band_coverage_pct, direction_hit_pct, bias_pct, folds[]
    """
    model_errs: dict[str, list[float]] = {k: [] for k in _MODEL_FNS}
    model_signed: dict[str, list[float]] = {k: [] for k in _MODEL_FNS}
    ens_errs: list[float] = []
    ens_signed: list[float] = []
    naive_errs: list[float] = []
    in_band = 0
    band_scored = 0
    dir_hits = 0
    dir_scored = 0
    fold_rows: list[dict] = []

    for k in range(folds):
        if k >= len(values):
            break
        actual = values[k]
        if actual is None or _isnan(actual) or abs(float(actual)) < _MIN_BASE:
            continue
        sub = values[k + 1:]
        if len(sub) < 5:
            break
        actual_f = float(actual)

        preds = _member_preds(sub)
        for name, pred in preds.items():
            ape = abs(pred - actual_f) / abs(actual_f) * 100.0
            model_errs[name].append(ape)
            model_signed[name].append((pred - actual_f) / abs(actual_f) * 100.0)

        # Naive baseline for this fold.
        naive_pred, _ = model_naive(sub)
        if naive_pred is not None:
            naive_errs.append(abs(naive_pred - actual_f) / abs(actual_f) * 100.0)

        row = {"k": k, "actual": round(actual_f, 2),
               "preds": {n: round(p, 2) for n, p in preds.items()},
               "naive": round(naive_pred, 2) if naive_pred is not None else None}

        if with_ensemble and preds:
            # Weights from an INNER backtest on the older history only -- this
            # is what prevents look-ahead leakage into the fold's weights.
            try:
                inner = backtest_report(sub, folds=inner_folds,
                                        with_ensemble=False)["model_mape"]
            except Exception:
                inner = {}
            point, _w, _ = _blend(preds, inner)
            if point is not None:
                ape = abs(point - actual_f) / abs(actual_f) * 100.0
                ens_errs.append(ape)
                ens_signed.append((point - actual_f) / abs(actual_f) * 100.0)

                sig = _sigma(preds, point, sub)
                lo, hi = point - sig, point + sig
                # A zero-width band carries no information about calibration
                # (it happens on perfectly flat series), so don't score it --
                # otherwise float noise reports "0% coverage" and we penalise
                # a symbol for being predictable.
                if sig > 1e-9:
                    tol = 1e-9 * max(1.0, abs(actual_f))
                    hit = (lo - tol) <= actual_f <= (hi + tol)
                    band_scored += 1
                    if hit:
                        in_band += 1
                else:
                    hit = None

                # Direction: did we call the sign of the YoY change correctly?
                base = sub[3] if len(sub) > 3 else None
                if base is not None and not _isnan(base) and abs(float(base)) > _MIN_BASE:
                    pred_up = point >= float(base)
                    act_up = actual_f >= float(base)
                    dir_scored += 1
                    if pred_up == act_up:
                        dir_hits += 1

                row.update({"ensemble": round(point, 2), "ape": round(ape, 2),
                            "low": round(lo, 2), "high": round(hi, 2),
                            "in_band": hit})
        fold_rows.append(row)

    def _mean(xs):
        return round(mean(xs), 2) if xs else None

    def _med(xs):
        m = _median(xs)
        return round(m, 2) if m is not None else None

    ensemble_mape = _mean(ens_errs)
    naive_mape = _mean(naive_errs)
    skill = None
    if ensemble_mape is not None and naive_mape is not None:
        if naive_mape < 1e-6:
            # The naive baseline is already perfect (flat series). Anything we
            # add can only hurt -- report zero skill, never a divide-by-zero.
            skill = 0.0 if ensemble_mape < 1e-6 else -100.0
        else:
            # >0 = we beat "no change"; <0 = the models are actively harmful.
            # Floored so one pathological symbol can't skew universe medians.
            skill = round(max(-200.0, (1.0 - ensemble_mape / naive_mape) * 100.0), 1)

    return {
        "n_folds": len(ens_errs) if with_ensemble else max(
            (len(e) for e in model_errs.values()), default=0),
        "model_mape": {n: _mean(e) for n, e in model_errs.items()},
        "model_median_ape": {n: _med(e) for n, e in model_errs.items()},
        "model_bias": {n: _mean(s) for n, s in model_signed.items()},
        "ensemble_mape": ensemble_mape,
        "ensemble_median_ape": _med(ens_errs),
        "naive_mape": naive_mape,
        "skill_pct": skill,
        "band_coverage_pct": (round(in_band / band_scored * 100.0, 1)
                              if band_scored else None),
        "direction_hit_pct": (round(dir_hits / dir_scored * 100.0, 1)
                              if dir_scored else None),
        "bias_pct": _mean(ens_signed),
        "folds": fold_rows,
    }


# ---------------------------------------------------------------- ensemble
def ensemble_forecast(values: list[float | None], weights: dict | None = None) -> dict:
    """
    Combine model_yoy + model_regression + model_seasonal, weighting each member
    by its recent walk-forward accuracy (inverse-MAPE). Members with a better
    backtest track record on THIS symbol get more say; this beats a plain mean
    when model skill differs (Bates & Granger 1969).

    Returns dict with:
        point            : inverse-MAPE weighted ensemble (None if no model)
        low, high        : +/- 1 sigma band (member spread vs. historical YoY
                           volatility, whichever is larger)
        growth_pct       : implied growth vs same_quarter_last_year
        member_preds     : {model_name: pred}
        member_mape      : {model_name: backtest MAPE %} (None where unscored)
        member_bias      : {model_name: mean SIGNED error %} (+ = over-forecast)
        weights          : {model_name: normalized weight used}
        blended_mape     : expected error of the SHIPPED ensemble, measured
                           walk-forward (falls back to the weighted average of
                           member MAPEs when the ensemble could not be scored)
        naive_mape       : error of the "same quarter last year" baseline
        skill_pct        : 100 * (1 - ensemble/naive); >0 means we add value
        band_coverage_pct: how often the actual fell inside low..high (~68% is
                           a well-calibrated band)
        direction_hit_pct: how often the YoY direction was called correctly
        bias_pct         : mean signed error of the ensemble (+ = too optimistic)
        n_backtest_folds : quarters the backtest could actually score
        n_models         : count of models that voted
        base_value       : v[3] (same quarter last year), for reference
    """
    v = values
    same_q_ly = v[3] if len(v) > 3 else None

    preds = _member_preds(v)

    _empty = {
        "point": None, "low": None, "high": None,
        "growth_pct": None, "member_preds": {}, "member_mape": {},
        "member_bias": {}, "weights": {}, "blended_mape": None,
        "naive_mape": None, "skill_pct": None, "band_coverage_pct": None,
        "direction_hit_pct": None, "bias_pct": None, "n_backtest_folds": 0,
        "n_models": 0, "base_value": same_q_ly,
    }
    if not preds:
        return _empty

    # Walk-forward evaluation of the whole stack (members + ensemble + naive
    # baseline + interval calibration). `weights` lets callers/tests inject
    # per-model MAPEs and skip the backtest entirely.
    if weights is None:
        try:
            report = backtest_report(v)
        except Exception:
            report = {}
        mapes = report.get("model_mape", {}) or {}
    else:
        report = {}
        mapes = dict(weights)

    point, norm_w, weighted_member_mape = _blend(preds, mapes)
    if point is None:
        return _empty

    sigma = _sigma(preds, point, v)
    low, high = point - sigma, point + sigma

    growth = None
    if same_q_ly is not None and abs(same_q_ly) > 1e-9:
        growth = round((point - same_q_ly) / abs(same_q_ly) * 100, 2)

    # Prefer the ensemble's OWN out-of-sample error; the weighted average of
    # member MAPEs is only a proxy (and a pessimistic one, since blending
    # cancels errors).
    ensemble_mape = report.get("ensemble_mape")
    blended_mape = ensemble_mape if ensemble_mape is not None else weighted_member_mape

    return {
        "point": float(point),
        "low": float(low),
        "high": float(high),
        "growth_pct": growth,
        "member_preds": {k: round(val, 2) for k, val in preds.items()},
        "member_mape": {k: mapes.get(k) for k in preds},
        "member_bias": {k: (report.get("model_bias", {}) or {}).get(k) for k in preds},
        "weights": norm_w,
        "blended_mape": blended_mape,
        "naive_mape": report.get("naive_mape"),
        "skill_pct": report.get("skill_pct"),
        "band_coverage_pct": report.get("band_coverage_pct"),
        "direction_hit_pct": report.get("direction_hit_pct"),
        "bias_pct": report.get("bias_pct"),
        "n_backtest_folds": int(report.get("n_folds") or 0),
        "n_models": len(preds),
        "base_value": same_q_ly,
    }


def _yoy_growth_stdev_frac(values: list[float | None]) -> float | None:
    growths = []
    for i in range(4, min(len(values), 8)):
        cur, prv = values[i - 4], values[i]
        if cur is None or prv is None or abs(prv) < _MIN_BASE:
            continue
        growths.append(_clamp_growth((cur - prv) / abs(prv)))
    if len(growths) < 2:
        return None
    return pstdev(growths)


# ---------------------------------------------------------------- guardrails
def detect_one_off(values: list[float | None], idx: int = 3, z: float = 2.0) -> bool:
    """
    True if values[idx] is > z sigma from the mean of the SURROUNDING points.
    We use this on v[3] (same-quarter-last-year) because that value is the
    base of the projection -- if it was a one-off, the forecast is garbage.
    """
    surrounding = [x for i, x in enumerate(values[:8])
                   if i != idx and x is not None and not _isnan(x)]
    if len(surrounding) < 3 or values[idx] is None or _isnan(values[idx]):
        return False
    m = mean(surrounding)
    s = pstdev(surrounding)
    if s < 1e-9:
        return False
    return abs(float(values[idx]) - m) / s > z


def detect_structural_break(values: list[float | None]) -> bool:
    """
    Cheap CUSUM-style check: the mean of the newest 4 quarters differs from
    the mean of the next 4 by more than 60%. Fires on demergers, M&A, GST-era
    accounting changes, etc.
    """
    clean = _clean(values[:8])
    if len(clean) < 8:
        return False
    a = mean(clean[:4])
    b = mean(clean[4:8])
    if abs(b) < 1e-9:
        return False
    return abs(a - b) / abs(b) > 0.6


def is_stale(prev_q_end_iso: str | None, max_days: int = 150) -> bool:
    """True if the last reported quarter is older than `max_days` -- probably a delinquent filer."""
    if not prev_q_end_iso:
        return True
    try:
        d = pd.Timestamp(prev_q_end_iso)
    except Exception:
        return True
    return (pd.Timestamp.now() - d).days > max_days

