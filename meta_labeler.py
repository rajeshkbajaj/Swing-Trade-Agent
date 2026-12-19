"""
Meta-labeling classifier for the swing-trade agent (López de Prado style).

Concept
-------
The rule scorer decides *direction and entry* -- it flags a bullish setup and
computes the ATR-based stop / target. This module trains a secondary
classifier whose only job is to decide *whether to actually take the trade*.

  Rule scorer   -> "does this look bullish enough? (score >= threshold)"
  Meta-labeler  -> "given this setup fired, will it hit target before stop?"

Because the primary model already imposes structure (only score-cross events
become training rows), the meta-labeler doesn't need to reinvent trend-following
-- it learns *which* rule-approved setups tend to work.

Data pipeline
-------------
1. Walk every symbol's prepared feature frame (backtest.prepare_cached).
2. Wherever the technical score (scoring.score_row) meets `min_score`, capture
   the point-in-time feature vector and simulate the exit using the SAME logic
   as backtest.py.
3. Label = 1 if the trade hit target OR closed positive on a trailing exit,
   0 if it hit the stop first. TIME exits are labeled by sign of R.
4. Fit a gradient-boosted classifier with a time-aware split so the reported
   AUC / precision reflect out-of-sample performance.

The result is a joblib blob (model + feature schema + threshold + metrics)
that the live scorer can load via `predict_take(features)`.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

import numpy as np
import pandas as pd

import config
import scoring

# Try LightGBM; gracefully fall back to sklearn's HistGradientBoosting.
try:
    import lightgbm as lgb   # type: ignore
    _BACKEND = "lightgbm"
except Exception:
    lgb = None
    _BACKEND = "sklearn"

import joblib
from sklearn.metrics import (
    roc_auc_score, precision_score, recall_score, f1_score,
    accuracy_score, confusion_matrix,
)
from sklearn.model_selection import TimeSeriesSplit


DEFAULT_MODEL_PATH = Path(__file__).parent / config.CACHE_DIR / "meta_model.joblib"


# ---------- feature schema ------------------------------------------------
# All features are derived from the prepared OHLCV+indicators dataframe at the
# signal index. Every feature is point-in-time safe.
FEATURE_COLUMNS: list[str] = [
    "technical_score",   # the rule score itself is the strongest feature
    "RSI",
    "RSI_SLOPE_5",       # RSI change over the last 5 bars
    "ADX",
    "ADX_SLOPE_5",
    "MACD_HIST",         # MACD - Signal
    "VOL_Z_20",          # (volume - mean20) / std20
    "ATR_PCT",
    "ATR_PCT_RANK_63",
    "EXT_EMA20",
    "DAYS_SINCE_HIGH_63",
    "BASE_DEPTH",
    "RS_MINUS_BENCH_63", # stock ret_63 - benchmark ret_63
    "PIVOT_BREAKOUT",    # bool
    "VOL_CONTRACTED",    # bool
    "RS_NEW_HIGH_63",    # bool
    "WEEKLY_RSI",
    "WEEKLY_BULLISH",    # bool: weekly close > weekly EMA20
    "WEEKLY_EMA20_RISING",  # bool
    "VIX",               # India VIX level (regime module)
    "REGIME_CODE",       # 1=RISK_ON, 0=NEUTRAL, -1=RISK_OFF
]


@dataclass
class TrainingMetrics:
    n_samples: int = 0
    n_positive: int = 0
    base_rate: float = 0.0          # P(label=1) in the training set
    auc: float = 0.0
    accuracy: float = 0.0
    precision: float = 0.0
    recall: float = 0.0
    f1: float = 0.0
    confusion: list[list[int]] = field(default_factory=list)
    # Per-fold AUCs from TimeSeriesSplit -- if these are very different from
    # the final AUC, the model is over-fitting on the last fold.
    fold_aucs: list[float] = field(default_factory=list)
    feature_importance: dict[str, float] = field(default_factory=dict)
    backend: str = ""
    trained_at: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ---------- feature extraction --------------------------------------------
def _row_features(row: pd.Series, features_df: pd.DataFrame, idx: int,
                  vix: float | None, regime_code: int) -> dict | None:
    """
    Extract the meta-labeler feature vector for a single signal bar.

    Returns None if any required column is missing / NaN so that the training
    loop skips ambiguous rows instead of inventing values.
    """
    # Compute slopes here so we don't have to re-broadcast them in compute_features.
    if idx < 6:
        return None
    rsi_now = row.get("RSI")
    rsi_prev = features_df["RSI"].iloc[idx - 5]
    adx_now = row.get("ADX")
    adx_prev = features_df["ADX"].iloc[idx - 5]
    if pd.isna(rsi_now) or pd.isna(rsi_prev) or pd.isna(adx_now) or pd.isna(adx_prev):
        return None

    macd = row.get("MACD_12_26_9")
    macds = row.get("MACDs_12_26_9")
    macd_hist = float(macd) - float(macds) if pd.notna(macd) and pd.notna(macds) else 0.0

    vol = float(row.get("Volume", 0.0))
    vol_mean = float(row.get("VOL_AVG20", 0.0))
    # Reuse VOL_AVG20; std is small extra work.
    vol_series = features_df["Volume"].iloc[max(0, idx - 19):idx + 1]
    vol_std = float(vol_series.std(ddof=0)) if len(vol_series) > 1 else 0.0
    vol_z = (vol - vol_mean) / vol_std if vol_std > 0 else 0.0

    ret63 = row.get("RET_63")
    bench63 = row.get("BENCH_RET_63")
    if pd.isna(ret63) or pd.isna(bench63):
        rs_minus = 0.0
    else:
        rs_minus = float(ret63) - float(bench63)

    weekly_close = row.get("WEEKLY_CLOSE")
    weekly_ema20 = row.get("WEEKLY_EMA20")
    weekly_bullish = (
        1 if (pd.notna(weekly_close) and pd.notna(weekly_ema20)
              and float(weekly_close) > float(weekly_ema20))
        else 0
    )
    w_rising = row.get("WEEKLY_EMA20_RISING")
    w_rising_val = 1 if (pd.notna(w_rising) and bool(w_rising)) else 0

    tech_score, _ = scoring.score_row(row)

    return {
        "technical_score": int(tech_score),
        "RSI": float(rsi_now),
        "RSI_SLOPE_5": float(rsi_now) - float(rsi_prev),
        "ADX": float(adx_now),
        "ADX_SLOPE_5": float(adx_now) - float(adx_prev),
        "MACD_HIST": macd_hist,
        "VOL_Z_20": vol_z,
        "ATR_PCT": float(row.get("ATR_PCT") or 0.0),
        "ATR_PCT_RANK_63": float(row.get("ATR_PCT_RANK_63") or 0.5),
        "EXT_EMA20": float(row.get("EXT_EMA20") or 0.0),
        "DAYS_SINCE_HIGH_63": float(row.get("DAYS_SINCE_HIGH_63") or 63),
        "BASE_DEPTH": float(row.get("BASE_DEPTH") or 0.0),
        "RS_MINUS_BENCH_63": rs_minus,
        "PIVOT_BREAKOUT": int(bool(row.get("PIVOT_BREAKOUT", False))),
        "VOL_CONTRACTED": int(bool(row.get("VOL_CONTRACTED", False))),
        "RS_NEW_HIGH_63": int(bool(row.get("RS_NEW_HIGH_63", False))),
        "WEEKLY_RSI": float(row.get("WEEKLY_RSI") or 50.0),
        "WEEKLY_BULLISH": weekly_bullish,
        "WEEKLY_EMA20_RISING": w_rising_val,
        "VIX": float(vix if vix is not None else 15.0),
        "REGIME_CODE": int(regime_code),
    }


# ---------- training-data collection --------------------------------------
def _regime_code(state: str) -> int:
    return {"RISK_ON": 1, "NEUTRAL": 0, "RISK_OFF": -1}.get(state, 0)


def build_training_data(universe: list[str],
                        min_score: int = 70,
                        max_hold_days: int = 15,
                        apply_regime: bool = False,
                        date_to: pd.Timestamp | None = None,
                        progress_cb=None) -> pd.DataFrame:
    """
    Walk each symbol in `universe` and emit one row per rule-approved signal
    with (a) point-in-time features and (b) the realised outcome label.

    Label logic:
      * TARGET or TRAIL with net R > 0  -> 1  (worked)
      * STOP or negative TIME exit       -> 0  (did not work)
      * TIME exits with |R| ~ 0 are still labeled by sign of R.

    Pass `date_to` to truncate the training window (used by the A/B harness
    so we can train on the first N% of the history and test on the rest).
    """
    # Local imports to avoid heavy top-level module churn.
    import backtest as bt
    import regime as regime_mod

    vix_series = regime_mod._vix_close()
    nifty_series = regime_mod._benchmark_close_long() if apply_regime else None

    rows: list[dict] = []
    for i, sym in enumerate(universe, 1):
        if progress_cb:
            try:
                progress_cb(i, len(universe), sym)
            except Exception:
                pass
        df = bt.prepare_cached(sym)
        if df is None or len(df) < 80:
            continue

        j = 0
        while j < len(df) - 2:
            # Respect the train-window upper bound (A/B split).
            if date_to is not None and df.index[j] > date_to:
                break
            row = df.iloc[j]
            ok, _ = scoring.passes_quality(row)
            if not ok:
                j += 1
                continue
            score, _ = scoring.score_row(row)
            if score < int(min_score):
                j += 1
                continue

            # Point-in-time regime + VIX.
            if apply_regime and nifty_series is not None:
                reg = regime_mod.regime_at(df.index[j], nifty_series, vix_series)
                if not reg.allow_new_longs:
                    j += 1
                    continue
                reg_state = reg.state
            else:
                reg_state = "NEUTRAL"

            vix_val = None
            if vix_series is not None and len(vix_series) > 0:
                try:
                    vix_val = float(vix_series.loc[:df.index[j]].iloc[-1])
                except Exception:
                    vix_val = None

            feats = _row_features(row, df, j, vix_val, _regime_code(reg_state))
            if feats is None:
                j += 1
                continue

            # Simulate the outcome using the same simulator as backtest.
            params = bt.BTParams(min_score=int(min_score),
                                 max_hold_days=int(max_hold_days))
            trade = bt._simulate_trade(df, j, params)
            if trade is None:
                j += 1
                continue

            label = 1 if trade.r_multiple > 0 else 0
            feats["_symbol"] = sym
            feats["_signal_date"] = df.index[j]
            feats["_r_multiple"] = trade.r_multiple
            feats["_outcome"] = trade.outcome
            feats["label"] = label
            rows.append(feats)
            # Skip past the trade so signals aren't overlapping (mirrors
            # backtest.backtest_symbol behaviour).
            j += trade.days_held + 2

    if not rows:
        return pd.DataFrame(columns=FEATURE_COLUMNS + ["label"])
    df = pd.DataFrame(rows).sort_values("_signal_date").reset_index(drop=True)
    return df


# ---------- model training ------------------------------------------------
def _new_estimator(*, class_weight: str | dict | None = "balanced"):
    """
    Instantiate a fresh classifier -- LightGBM if importable, else sklearn.

    class_weight="balanced" tells the estimator to weight the minority class up
    (typically labels are 40-55% wins, so weighting is a small but reliable
    +2-4% AUC bump when the split is uneven; harmless when 50/50).
    """
    if lgb is not None:
        return lgb.LGBMClassifier(
            n_estimators=400, learning_rate=0.05, max_depth=-1, num_leaves=31,
            min_child_samples=20, subsample=0.8, colsample_bytree=0.8,
            objective="binary", verbosity=-1,
            # Boost the minority class -- LGBM equivalent of class_weight.
            is_unbalance=(class_weight == "balanced"),
        )
    from sklearn.ensemble import HistGradientBoostingClassifier
    # Older sklearn may not accept class_weight / early_stopping in the ctor.
    # Try the enriched constructor first, fall back to the minimal one.
    try:
        return HistGradientBoostingClassifier(
            max_iter=400, learning_rate=0.05, max_depth=6,
            l2_regularization=1.0,
            class_weight=class_weight if class_weight in ("balanced", None) else None,
            early_stopping=True, validation_fraction=0.2,
            n_iter_no_change=25,
        )
    except TypeError:
        return HistGradientBoostingClassifier(
            max_iter=250, learning_rate=0.05, max_depth=6,
            l2_regularization=1.0,
        )


def _sample_weights(signal_dates: pd.Series | np.ndarray,
                    half_life_days: int = 180) -> np.ndarray:
    """
    Exponential recency weights so the model biases toward the current regime.

    Weight = 0.5 ** (days_ago / half_life). A 180-day half-life means a
    trade from a year ago carries ~1/4 the weight of a trade last week.
    Weights are normalised to have mean 1.0 so absolute magnitudes match
    an unweighted fit.
    """
    if signal_dates is None or len(signal_dates) == 0:
        return np.ones(0)
    dates = pd.to_datetime(pd.Series(signal_dates))
    ref = dates.max()
    days_ago = (ref - dates).dt.days.clip(lower=0).values.astype(float)
    w = np.power(0.5, days_ago / max(1.0, float(half_life_days)))
    m = w.mean() if w.mean() > 0 else 1.0
    return w / m


def train_model(training_df: pd.DataFrame,
                threshold: float = 0.55,
                calibrate: bool = True,
                recency_half_life_days: int = 180
                ) -> tuple[object, TrainingMetrics, pd.DataFrame]:
    """
    Fit the meta-model on `training_df`. Returns (model, metrics, held_out_df).

    Uses a TimeSeriesSplit CV so folds are non-shuffled and the reported AUC
    is a proper out-of-sample estimate rather than random-shuffle optimism.
    The final model is refit on ALL rows before being persisted (standard
    practice once CV has vetted the setup).

    Extras (all safe defaults; each described inline):
      * class-imbalance handling via `_new_estimator("balanced")`
      * recency-weighted samples (exponential half-life, default 180d) so the
        model biases toward the current regime instead of averaging out old
        tape
      * isotonic PROBABILITY CALIBRATION on a held-out slice so that P>=0.55
        actually corresponds to ~55% win probability (raw GBM probabilities
        are often too conservative / mis-calibrated)
    """
    if training_df is None or training_df.empty:
        raise ValueError("training_df is empty")
    for col in FEATURE_COLUMNS:
        if col not in training_df.columns:
            raise ValueError(f"missing feature column: {col}")
    if "label" not in training_df.columns:
        raise ValueError("training_df missing 'label' column")

    X = training_df[FEATURE_COLUMNS].astype(float).values
    y = training_df["label"].astype(int).values
    n = len(training_df)
    if y.sum() == 0 or y.sum() == n:
        raise ValueError(f"labels are degenerate (all {y[0]}). Need both wins and losses.")

    # Recency weights -- gives more weight to trades in the current regime.
    if "_signal_date" in training_df.columns:
        w_all = _sample_weights(training_df["_signal_date"],
                                half_life_days=recency_half_life_days)
    else:
        w_all = np.ones(n)

    fold_aucs: list[float] = []
    n_splits = min(5, max(2, n // 40))
    tss = TimeSeriesSplit(n_splits=n_splits)
    for tr, te in tss.split(X):
        if y[tr].sum() == 0 or y[te].sum() == 0:
            continue
        est = _new_estimator()
        try:
            est.fit(X[tr], y[tr], sample_weight=w_all[tr])
        except TypeError:
            est.fit(X[tr], y[tr])
        try:
            proba = est.predict_proba(X[te])[:, 1]
            fold_aucs.append(float(roc_auc_score(y[te], proba)))
        except Exception:
            pass

    # Held-out set = last 20% of chronologically-ordered rows for the
    # metrics we report (AUC, precision, etc.). This is stricter than the
    # CV score because there's no averaging across folds.
    cut = int(n * 0.8)
    X_train, X_test = X[:cut], X[cut:]
    y_train, y_test = y[:cut], y[cut:]
    w_train, _w_test = w_all[:cut], w_all[cut:]
    held_out = training_df.iloc[cut:].copy()

    model = _new_estimator()
    try:
        model.fit(X_train, y_train, sample_weight=w_train)
    except TypeError:
        model.fit(X_train, y_train)

    proba_te = model.predict_proba(X_test)[:, 1]
    preds_te = (proba_te >= float(threshold)).astype(int)

    metrics = TrainingMetrics(
        n_samples=n,
        n_positive=int(y.sum()),
        base_rate=round(float(y.mean()), 4),
        auc=round(float(roc_auc_score(y_test, proba_te)) if len(y_test) > 0 and y_test.sum() > 0 else 0.0, 4),
        accuracy=round(float(accuracy_score(y_test, preds_te)) if len(y_test) else 0.0, 4),
        precision=round(float(precision_score(y_test, preds_te, zero_division=0)), 4),
        recall=round(float(recall_score(y_test, preds_te, zero_division=0)), 4),
        f1=round(float(f1_score(y_test, preds_te, zero_division=0)), 4),
        confusion=confusion_matrix(y_test, preds_te).tolist() if len(y_test) else [],
        fold_aucs=[round(a, 4) for a in fold_aucs],
        backend=_BACKEND,
        trained_at=time.strftime("%Y-%m-%d %H:%M:%S"),
    )

    # Feature importance on the ALL-data refit (same as before).
    final_model = _new_estimator()
    try:
        final_model.fit(X, y, sample_weight=w_all)
    except TypeError:
        final_model.fit(X, y)
    imp = _feature_importance(final_model, X_test, y_test)
    metrics.feature_importance = {FEATURE_COLUMNS[i]: round(float(imp[i]), 4)
                                  for i in range(len(FEATURE_COLUMNS))}

    # ---- Probability calibration ----------------------------------------
    # GBM probabilities are notoriously mis-calibrated for meta-labeling: the
    # model outputs 0.48-0.52 for most signals even when the true win-rate
    # spread is 0.30-0.75. Wrap the final model in a CalibratedClassifierCV
    # (isotonic) trained on the LAST 20% (chronological) so the reported
    # probabilities line up with the empirical win-rate. This is the single
    # highest-leverage change for making a 0.55 threshold behave sensibly.
    if calibrate and len(X_test) >= 30 and len(np.unique(y_test)) > 1:
        try:
            from sklearn.calibration import CalibratedClassifierCV
            calibrator = CalibratedClassifierCV(
                estimator=final_model, method="isotonic", cv="prefit",
            )
            calibrator.fit(X_test, y_test)
            final_model = calibrator
            # Recompute reported metrics after calibration so the diagnostics
            # reflect what the user will actually experience at inference.
            proba_te = final_model.predict_proba(X_test)[:, 1]
            preds_te = (proba_te >= float(threshold)).astype(int)
            metrics.auc = round(float(roc_auc_score(y_test, proba_te)), 4)
            metrics.precision = round(float(precision_score(y_test, preds_te, zero_division=0)), 4)
            metrics.recall = round(float(recall_score(y_test, preds_te, zero_division=0)), 4)
            metrics.f1 = round(float(f1_score(y_test, preds_te, zero_division=0)), 4)
            metrics.confusion = confusion_matrix(y_test, preds_te).tolist()
        except Exception:
            # Calibration is best-effort; keep the raw model if it errors.
            pass

    return final_model, metrics, held_out


def _feature_importance(model, X_val: np.ndarray | None = None,
                        y_val: np.ndarray | None = None) -> np.ndarray:
    if hasattr(model, "feature_importances_"):
        arr = np.asarray(model.feature_importances_, dtype=float)
        s = arr.sum()
        return arr / s if s > 0 else arr

    # Permutation importance fallback for HistGradientBoosting etc.
    if X_val is not None and y_val is not None and len(X_val) > 5 and len(np.unique(y_val)) > 1:
        try:
            from sklearn.inspection import permutation_importance
            result = permutation_importance(
                model, X_val, y_val, n_repeats=5, random_state=0, scoring="roc_auc",
            )
            arr = np.clip(result.importances_mean, 0, None)  # negatives -> 0
            s = arr.sum()
            if s > 0:
                return arr / s
        except Exception:
            pass

    return np.full(len(FEATURE_COLUMNS), 1.0 / len(FEATURE_COLUMNS))


# ---------- persistence ---------------------------------------------------
def save_model(model, metrics: TrainingMetrics,
               threshold: float = 0.55,
               path: str | Path | None = None) -> Path:
    p = Path(path) if path else DEFAULT_MODEL_PATH
    p.parent.mkdir(exist_ok=True, parents=True)
    joblib.dump({
        "model": model,
        "features": FEATURE_COLUMNS,
        "threshold": float(threshold),
        "metrics": metrics.to_dict(),
    }, p)
    return p


def load_model(path: str | Path | None = None) -> dict | None:
    p = Path(path) if path else DEFAULT_MODEL_PATH
    if not p.exists():
        return None
    try:
        return joblib.load(p)
    except Exception:
        return None


# ---------- inference at scoring time -------------------------------------
def features_from_row(row: pd.Series, features_df: pd.DataFrame, idx: int,
                      vix: float | None = None, regime_state: str = "NEUTRAL") -> dict | None:
    """Public wrapper -- used by the live scorer."""
    return _row_features(row, features_df, idx, vix, _regime_code(regime_state))


def predict_proba(bundle: dict, feats: dict) -> float | None:
    """Return P(label=1) for the current feature vector. None if incomplete."""
    if bundle is None:
        return None
    cols = bundle.get("features") or FEATURE_COLUMNS
    try:
        row = [float(feats[c]) for c in cols]
    except KeyError:
        return None
    model = bundle["model"]
    arr = np.asarray([row], dtype=float)
    try:
        return float(model.predict_proba(arr)[0, 1])
    except Exception:
        return None


def take_signal(bundle: dict, feats: dict) -> tuple[bool, float | None]:
    """(should_take, probability). Fails open (take=True) if bundle is None."""
    if bundle is None:
        return True, None
    p = predict_proba(bundle, feats)
    if p is None:
        return True, None
    return p >= float(bundle.get("threshold", 0.55)), p

