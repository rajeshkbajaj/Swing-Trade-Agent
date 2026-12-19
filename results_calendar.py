"""
Upcoming-results calendar with prior-quarter comparison and a naive
trend-based prediction for the next quarter.

Design:
- Uses NSE calendar for announce dates.
- Pulls quarterly income-statement rows from yfinance for Revenue and Net Income
  (EPS is derived from Net Income / shares_outstanding when EPS itself is
  missing, which is common on NSE symbols).
- Predicts next-quarter Revenue & EPS as
      YoY_same_quarter_value * (1 + avg_YoY_growth_over_last_N_quarters)
  Confidence is a simple 0-100 score derived from
      * how many past quarters we have (more = better)
      * consistency of growth (low stddev of YoY growth = higher confidence)
- All I/O is cached on disk to keep repeated scans fast and Yahoo happy. The
  module is intentionally fail-open: any missing field returns None rather
  than raising, so a partial dataset still renders in the UI.

⚠️ IMPORTANT: this is a naive statistical projection, NOT a fundamental
forecast. It has no idea about guidance, orders, sector cycles, one-offs,
or macro shocks. Treat it as a "what would the trend say?" reference and
size trades against actual results as they print.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable

import pandas as pd

import config
import json_store

# --- optional plug-ins (each fails-open with a no-op stub) -----------------
try:
    from nse_calendar import nse_next_result_date, refresh_nse_calendar
except Exception:
    def nse_next_result_date(_symbol: str):  # type: ignore
        return None
    def refresh_nse_calendar(force: bool = False):  # type: ignore
        return {}

try:
    from predictions_log import log_prediction, symbol_mape, log_no_data
except Exception:
    def log_prediction(*_a, **_kw):  # type: ignore
        return None
    def symbol_mape(_symbol: str):  # type: ignore
        return None, 0
    def log_no_data(*_a, **_kw):  # type: ignore
        return None

try:
    from predictions_log import edge_weight_calibration
except Exception:
    def edge_weight_calibration(*_a, **_kw):  # type: ignore
        return {}

_EDGE_CALIB: dict = {"ts": 0.0, "mults": {}, "detail": {}}
_EDGE_CALIB_TTL_S = 10 * 60


def _edge_mults() -> dict[str, float]:
    """Cached {signal: weight multiplier} fitted from graded predictions."""
    now = time.time()
    if now - _EDGE_CALIB["ts"] > _EDGE_CALIB_TTL_S:
        try:
            detail = edge_weight_calibration() or {}
        except Exception:
            detail = {}
        _EDGE_CALIB.update(ts=now, detail=detail,
                           mults={k: float(v.get("mult", 1.0)) for k, v in detail.items()})
    return _EDGE_CALIB["mults"]

try:
    from screener_client import fetch_quarterly as _screener_quarterly
except Exception:
    def _screener_quarterly(_symbol: str):  # type: ignore
        return None

try:
    from moneycontrol_client import (
        fetch_quarterly as _mc_quarterly,
        warm_symbols as _mc_warm_symbols,
        shutdown as _mc_shutdown,
        reset_for_scan as _mc_reset_for_scan,
    )
except Exception:
    def _mc_quarterly(_symbol: str):  # type: ignore
        return None
    def _mc_warm_symbols(_syms, progress_cb=None):  # type: ignore
        return {}
    def _mc_shutdown():  # type: ignore
        return None
    def _mc_reset_for_scan():  # type: ignore
        return None

# Module-level toggle set by upcoming_results(): "never" | "auto" | "always".
_MC_MODE: str = "always"


try:
    from forecast_models import (
        ensemble_forecast, detect_one_off, detect_structural_break,
    )
except Exception:
    def ensemble_forecast(_values):  # type: ignore
        return {"point": None, "low": None, "high": None, "growth_pct": None,
                "member_preds": {}, "n_models": 0, "base_value": None}
    def detect_one_off(_v, idx=3, z=2.0):  # type: ignore
        return False
    def detect_structural_break(_v):  # type: ignore
        return False

_CACHE_FILE = Path(__file__).parent / config.CACHE_DIR / "results_calendar.json"
_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)

_TTL_HOURS = 12  # quarterly financials change rarely; 12h is plenty

# Minimum gap between FORCED NSE calendar refreshes (same-day scans).
_NSE_FORCE_MIN_INTERVAL_S = 20 * 60
_NSE_LAST_FORCED = 0.0


# ------------------------------------------------------------------ dataclass
@dataclass
class ResultForecast:
    symbol: str
    announce_date: str | None = None            # ISO date of next earnings
    announce_source: str = ""                   # "NSE" or ""
    days_away: int | None = None
    financials_source: str = ""                 # "Screener" or "MoneyControl" or ""
    financials_basis: str = ""                  # "consolidated" | "standalone" | ""
    prev_q_end: str | None = None               # end date of last reported quarter
    prev_revenue_cr: float | None = None        # ₹ crore
    prev_net_income_cr: float | None = None
    prev_eps: float | None = None
    yoy_revenue_growth_pct: float | None = None
    yoy_eps_growth_pct: float | None = None
    predicted_revenue_cr: float | None = None
    predicted_revenue_low_cr: float | None = None   # ~68% band lower bound
    predicted_revenue_high_cr: float | None = None  # ~68% band upper bound
    predicted_eps: float | None = None
    predicted_eps_low: float | None = None
    predicted_eps_high: float | None = None
    predicted_revenue_growth_pct: float | None = None
    predicted_eps_growth_pct: float | None = None
    # Individual ensemble member outputs (for the "Members" tooltip / debug).
    member_rev_preds: dict = field(default_factory=dict)
    member_eps_preds: dict = field(default_factory=dict)
    member_rev_weights: dict = field(default_factory=dict)  # inverse-MAPE weights
    n_models_rev: int = 0
    # Guardrail flags -- if any is True, the projection is suspicious.
    flag_one_off_base: bool = False
    flag_structural_break: bool = False
    flag_stale_data: bool = False
    flag_eps_one_off: bool = False
    flag_eps_break: bool = False
    quarter_mismatch: str = ""                  # "" | "reported" | "missing"
    confidence: int = 0                         # 0-100 (heuristic OR MAPE-based)
    confidence_source: str = "heuristic"        # "heuristic" | "backtest" | "mape" | "blended"
    historical_mape_pct: float | None = None    # from predictions_log (realized)
    backtest_mape_pct: float | None = None       # walk-forward ensemble MAPE
    # --- richer walk-forward diagnostics (see forecast_models.backtest_report)
    backtest_naive_mape_pct: float | None = None    # "same quarter last year"
    backtest_skill_pct: float | None = None         # 100*(1 - ens/naive); >0 = adds value
    backtest_band_hit_pct: float | None = None      # % of folds inside low..high (~68 ideal)
    backtest_dir_hit_pct: float | None = None       # % of folds with correct YoY direction
    backtest_bias_pct: float | None = None          # mean signed error (+ = too optimistic)
    n_backtest_folds: int = 0                       # quarters actually scored
    member_rev_mape: dict = field(default_factory=dict)   # per-model backtest MAPE
    n_graded: int = 0                           # count of prior predictions with actuals
    n_quarters: int = 0                         # quarters of history used
    # EPS walk-forward diagnostics (EPS carries ~half the Result Edge weight).
    eps_backtest_mape_pct: float | None = None
    eps_backtest_skill_pct: float | None = None
    n_eps_backtest_folds: int = 0
    # Confidence/note BEFORE the announce-date-dependent quarter check, so the
    # check can be re-applied idempotently whenever the announce date changes.
    confidence_base: int = 0
    note_base: str = ""
    quarter_check_ready: bool = False           # True once _populate_forecast ran
    # External (non-financials) signals.
    beat_rate_pct: float | None = None          # % of recent quarters beating consensus (MC)
    n_beat_quarters: int = 0
    price_ret_20d_pct: float | None = None      # pre-result run-up (cached OHLCV)
    sector_index: str = ""
    sector_score: float | None = None           # sector_trends month bull score
    # Pre-announcement run-up history (10 sessions before past results).
    # Display-only until graded run-ups show it is predictive.
    past_runup_avg_pct: float | None = None
    past_runup_excess_pct: float | None = None  # vs Nifty
    past_runup_hit_pct: float | None = None     # % of past events beating Nifty
    n_past_runups: int = 0
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------- cache
# Phase 2 runs up to `max_workers` threads, each of which used to read AND
# rewrite the WHOLE json file for every symbol. That is O(n^2) disk churn on a
# 200-symbol scan and can truncate/corrupt the file if two threads write at the
# same moment. We now keep a single in-memory copy behind a lock, write
# atomically (tmp + os.replace) and throttle flushes.
from threading import Lock as _CacheLock  # noqa: E402

_CACHE_MUTEX = _CacheLock()
_CACHE_MEM: dict | None = None
_CACHE_LAST_FLUSH = 0.0
_CACHE_FLUSH_EVERY_S = 5.0
_CACHE_MAX_AGE_S = 7 * 86400
# Bump whenever scoring/forecast logic changes so rows computed by older code
# are recomputed instead of being reused for up to _TTL_HOURS.
_CACHE_SCHEMA = 3


def _load_cache() -> dict:
    """Shared, process-wide cache dict (loaded from disk once, old rows pruned)."""
    global _CACHE_MEM
    with _CACHE_MUTEX:
        if _CACHE_MEM is None:
            try:
                raw = json.loads(_CACHE_FILE.read_text()) if _CACHE_FILE.exists() else {}
            except Exception:
                raw = {}
            now = time.time()
            _CACHE_MEM = {k: v for k, v in raw.items()
                          if isinstance(v, dict)
                          and now - float(v.get("ts", 0) or 0) < _CACHE_MAX_AGE_S}
        return _CACHE_MEM


def _cache_put(sym: str, row: dict) -> None:
    """Insert under the lock so json.dumps in _save_cache never sees a mutating dict."""
    _load_cache()
    with _CACHE_MUTEX:
        _CACHE_MEM[sym] = row


def _save_cache(cache: dict | None = None, force: bool = False) -> None:
    """Atomically persist the in-memory cache (throttled unless `force`)."""
    global _CACHE_LAST_FLUSH
    with _CACHE_MUTEX:
        payload = _CACHE_MEM if cache is None else cache
        if payload is None:
            return
        now = time.time()
        if not force and (now - _CACHE_LAST_FLUSH) < _CACHE_FLUSH_EVERY_S:
            return
        try:
            json_store.write_json(_CACHE_FILE, payload)
            _CACHE_LAST_FLUSH = now
        except Exception:
            pass


def _fresh(row: dict) -> bool:
    return (row.get("v") == _CACHE_SCHEMA
            and (time.time() - float(row.get("ts", 0) or 0)) < _TTL_HOURS * 3600)


def _mape_to_conf(m: float, base_rate: float = 25.0, scale: float = 10.0) -> int:
    """
    Convert MAPE (%) to a 0-100 confidence: 50 + 50*tanh(-(m - base_rate)/scale).
    Centred at 50 when m == base_rate (NSE equities ~25%); e.g. 15% -> ~88,
    25% -> 50, 40% -> ~5.
    """
    import math
    try:
        conf = 50.0 + 50.0 * math.tanh(-(float(m) - base_rate) / scale)
        return int(round(min(100, max(0, conf))))
    except Exception:
        return 0


# ------------------------------------------------------------------ helpers
def _pct_change(new, old) -> float | None:
    try:
        if new is None or old is None:
            return None
        old_f = float(old)
        if abs(old_f) < 1e-9:
            return None
        return round((float(new) - old_f) / abs(old_f) * 100.0, 2)
    except Exception:
        return None


def _staleness_penalty(quarter_end_iso: str | None, today: date | None = None) -> tuple[bool, int]:
    """
    Calculate staleness penalty (0 to -20) and binary flag for diagnostics.

    Returns (flag_stale_data: bool, penalty: int)

    Logic (Indian listed cos file within 45d, 60d for Q4, so on the NEXT
    announce day the latest quarter is normally ~135-150 days old):
    - 0-160 days:   normal cycle, penalty=0
    - 160-220 days: late, penalty scales from 0 to -10
    - 220+ days:    stale, penalty=-20, flag=True
    """
    if quarter_end_iso is None:
        return False, 0

    try:
        if today is None:
            today = date.today()
        qe = date.fromisoformat(quarter_end_iso)
        days_old = (today - qe).days

        if days_old <= 160:
            return False, 0
        elif days_old <= 220:
            return False, int(-10 * (days_old - 160) / 60)
        else:
            return True, -20
    except Exception:
        return False, 0


def _quarter_gap(prev_q_end: str | None, announce_iso: str | None) -> str | None:
    """'reported' if the announced quarter is already in the data; 'missing'
    if a quarter between prev_q_end and the announced one is absent."""
    if not prev_q_end or not announce_iso:
        return None
    try:
        target = (pd.Timestamp(announce_iso) - pd.offsets.QuarterEnd()).normalize()
        gap = (target - pd.Timestamp(prev_q_end)).days
    except Exception:
        return None
    if gap < 45:
        return "reported"
    if gap > 140:
        return "missing"
    return None


# --------------------------------------------------------------- prediction
def _confidence(n_yoy: int, growths_pct: list[float]) -> int:
    """0-100 confidence: more history + tighter growth spread = higher."""
    if n_yoy <= 0:
        return 0
    base = min(60, n_yoy * 15)   # 15/30/45/60 for 1..4 pairs
    if len(growths_pct) >= 2:
        s = pd.Series(growths_pct)
        # Coefficient of variation (bounded); tighter -> more points.
        mean = abs(s.mean()) + 1e-6
        cv = float(s.std(ddof=0) / mean)
        # cv 0 -> +40, cv 1+ -> 0.
        base += int(max(0, 40 * (1 - min(cv, 1.0))))
    return int(max(0, min(100, base)))


# ------------------------------------------------------------ per-symbol job
def _load_history(sym: str, state: "_ScanState | None" = None,
                  with_basis: bool = False) -> tuple:
    """
    Return (revenues, eps_values, prev_q_end_iso, source, prev_net_income_cr),
    plus a 6th element `basis` ("consolidated"/"standalone"/"") when
    `with_basis` is True. The 5-tuple default keeps app.py callers working.

    Preference order (per user request 2026-10-06):
      1. Screener.in   -- deeper history, most reliable; try first.
      2. MoneyControl  -- fallback when Screener unavailable or thin.
      3. Yahoo         -- last resort fallback (intentionally disabled).

    Lists are newest-first. `state` carries the per-scan MC mode and Screener
    breaker; when omitted (ad-hoc calls) a fresh one is used.
    """
    def _out(q: list[dict], src: str) -> tuple:
        res = ([x.get("revenue_cr") for x in q], [x.get("eps") for x in q],
               q[0].get("quarter_end"), src, q[0].get("net_profit_cr"))
        return res + (str(q[0].get("basis") or ""),) if with_basis else res

    st = state or _ScanState(_MC_MODE)
    # 1. Screener first -- deeper history (12-20 quarters), more reliable source.
    # Unless the per-scan circuit breaker has disabled it (typical when the network
    # is blocking screener.in and every call wastes ~2s on retries).
    quarters = None
    if st.screener_available():
        try:
            quarters = _screener_quarterly(sym)
        except Exception:
            quarters = None
        # A thin-but-present list proves Screener is reachable; only None counts.
        st.record_screener(quarters is not None)
    if quarters and len(quarters) >= 5:
        return _out(quarters, "Screener")

    # 2. MoneyControl fallback when Screener is unavailable or returns thin data.
    # MoneyControl is fastest when enabled; disk-cached aggressively.
    if st.mc_mode != "never":
        try:
            mc_quarters = _mc_quarterly(sym)
        except Exception:
            mc_quarters = None
        if mc_quarters and len(mc_quarters) >= 5:
            return _out(mc_quarters, "MoneyControl")

    # 3. Yahoo fallback intentionally disabled.
    empty = ([], [], None, "", None)
    return empty + ("",) if with_basis else empty


def _compute_symbol(sym: str, state: "_ScanState | None" = None) -> ResultForecast:
    sym = sym.strip().upper()
    fc = ResultForecast(symbol=sym)

    # 1. Announce date: NSE only.
    d_iso = None
    try:
        d_iso = nse_next_result_date(sym)
        if d_iso:
            fc.announce_source = "NSE"
    except Exception:
        d_iso = None
    fc.announce_date = d_iso
    if d_iso:
        try:
            fc.days_away = (date.fromisoformat(d_iso) - date.today()).days
        except Exception:
            fc.days_away = None

    # 2. Financials: Screener (12-20 quarters) preferred, then MoneyControl.
    revenues, eps_values, prev_q_end, fin_src, prev_np, basis = _load_history(
        sym, state, with_basis=True)
    fc.financials_source = fin_src
    fc.financials_basis = basis
    fc.prev_q_end = prev_q_end
    if revenues:
        fc.prev_revenue_cr = revenues[0]
    if eps_values:
        fc.prev_eps = eps_values[0]
    fc.prev_net_income_cr = prev_np

    if not revenues:
        fc.note = "No quarterly financials from Screener or MoneyControl"
        # Persist the miss so silent-vanish cases (DMART, etc.) are
        # inspectable later instead of disappearing.  Anchors the entry on
        # the announced quarter-end when we have one, else on today.
        try:
            _tqe = None
            if fc.announce_date:
                try:
                    from datetime import date as _date
                    _d = _date.fromisoformat(fc.announce_date)
                    # Snap to the prior quarter-end (approx) so backfill can
                    # still line up with reality when it publishes.
                    import pandas as _pd
                    _tqe = (_pd.Timestamp(_d) - _pd.offsets.QuarterEnd()).date().isoformat()
                except Exception:
                    _tqe = None
            log_no_data(
                sym, target_quarter_end=_tqe,
                note=fc.note,
                attempted_sources=["Screener", "MoneyControl"],
            )
        except Exception:
            pass
        return fc

    # Fill YoY, ensemble projection, guardrails, confidence and note.
    _populate_forecast(fc, sym, revenues, eps_values, prev_q_end)
    _attach_beat_history(fc, state)
    _attach_market_signals(fc, state)
    _attach_runup_history(fc)
    _note_source_switch(fc, (_load_cache().get(sym) or {}).get("data") or {})

    # 6. Log this prediction for future grading (incl. the grade/edge we gave,
    #    so the accuracy scorecard can compare our call vs the actual result).
    #    Skip when the announced quarter doesn't line up with prev_q_end: the
    #    log keeps the EARLIEST prediction per target quarter, so an early or
    #    mis-targeted forecast would become the one that gets graded.
    if fc.quarter_mismatch:
        return fc
    try:
        _edge, _grade, _ = compute_result_edge(fc)
    except Exception:
        _edge, _grade = None, None
    try:
        log_prediction(
            sym, fc.prev_q_end, fc.predicted_revenue_cr, fc.predicted_eps,
            result_grade=_grade,
            result_edge=_edge,
            predicted_revenue_growth_pct=fc.predicted_revenue_growth_pct,
            predicted_eps_growth_pct=fc.predicted_eps_growth_pct,
            prev_revenue_cr=fc.prev_revenue_cr,
            prev_eps=fc.prev_eps,
            same_q_ly_revenue_cr=(revenues[3] if len(revenues) > 3 else None),
            same_q_ly_eps=(eps_values[3] if len(eps_values) > 3 else None),
            financials_source=fc.financials_source,
            confidence=fc.confidence,
            financials_basis=fc.financials_basis or None,
            beat_rate_pct=fc.beat_rate_pct,
            price_ret_20d_pct=fc.price_ret_20d_pct,
            sector_score=fc.sector_score,
            announce_date=fc.announce_date,
            past_runup_excess_pct=fc.past_runup_excess_pct,
            past_runup_hit_pct=fc.past_runup_hit_pct,
        )
    except Exception:
        pass

    return fc


def _populate_forecast(fc: "ResultForecast", sym: str,
                       revenues: list, eps_values: list,
                       prev_q_end: str | None) -> "ResultForecast":
    """
    Fill an already-source-tagged ResultForecast with YoY growth, the ensemble
    projection, guardrail flags, calibrated confidence and the note field.

    This is the shared core used by both the normal scan (`_compute_symbol`) and
    the per-source comparison view (`forecast_from_source`). It does NOT log the
    prediction -- the caller decides whether to log.
    """
    fc.prev_q_end = fc.prev_q_end or prev_q_end
    # YoY on prev quarter (t vs t-4).
    if len(revenues) >= 5:
        fc.yoy_revenue_growth_pct = _pct_change(revenues[0], revenues[4])
    if len(eps_values) >= 5:
        fc.yoy_eps_growth_pct = _pct_change(eps_values[0], eps_values[4])
        # Growth off a zero/loss base is undefined, not "+300%".
        if eps_values[4] is None or eps_values[4] <= 0:
            fc.yoy_eps_growth_pct = None

    # 3. Ensemble forecast (yoy + regression + seasonal).
    rev_ens = ensemble_forecast(revenues)
    eps_ens = ensemble_forecast(eps_values) if eps_values else {
        "point": None, "low": None, "high": None, "growth_pct": None,
        "member_preds": {}, "n_models": 0,
    }

    if rev_ens["point"] is not None:
        fc.predicted_revenue_cr = round(rev_ens["point"], 2)
        fc.predicted_revenue_low_cr = round(rev_ens["low"], 2) if rev_ens["low"] is not None else None
        fc.predicted_revenue_high_cr = round(rev_ens["high"], 2) if rev_ens["high"] is not None else None
        fc.predicted_revenue_growth_pct = rev_ens["growth_pct"]
        fc.member_rev_preds = rev_ens["member_preds"]
        fc.member_rev_weights = rev_ens.get("weights", {})
        fc.n_models_rev = rev_ens["n_models"]

    if eps_ens["point"] is not None:
        fc.predicted_eps = round(eps_ens["point"], 2)
        fc.predicted_eps_low = round(eps_ens["low"], 2) if eps_ens["low"] is not None else None
        fc.predicted_eps_high = round(eps_ens["high"], 2) if eps_ens["high"] is not None else None
        fc.predicted_eps_growth_pct = eps_ens["growth_pct"]
        fc.member_eps_preds = eps_ens["member_preds"]
    if len(eps_values) > 3 and (eps_values[3] is None or eps_values[3] <= 0):
        fc.predicted_eps_growth_pct = None

    fc.n_quarters = len([v for v in revenues if v is not None])

    # Walk-forward ensemble diagnostics (per-symbol backtest) -- drives
    # confidence when we don't yet have enough realized (graded) predictions.
    _bt = rev_ens.get("blended_mape")
    fc.backtest_mape_pct = round(float(_bt), 2) if _bt is not None else None
    fc.backtest_naive_mape_pct = rev_ens.get("naive_mape")
    fc.backtest_skill_pct = rev_ens.get("skill_pct")
    fc.backtest_band_hit_pct = rev_ens.get("band_coverage_pct")
    fc.backtest_dir_hit_pct = rev_ens.get("direction_hit_pct")
    fc.backtest_bias_pct = rev_ens.get("bias_pct")
    fc.n_backtest_folds = int(rev_ens.get("n_backtest_folds") or 0)
    fc.member_rev_mape = rev_ens.get("member_mape", {}) or {}

    _ebt = eps_ens.get("blended_mape")
    fc.eps_backtest_mape_pct = round(float(_ebt), 2) if _ebt is not None else None
    fc.eps_backtest_skill_pct = eps_ens.get("skill_pct")
    fc.n_eps_backtest_folds = int(eps_ens.get("n_backtest_folds") or 0)

    # 4. Guardrails. Each detector is isolated so one failure can't silently
    # skip the others (notably the staleness check).
    def _guard(fn, *a, **kw):
        try:
            return bool(fn(*a, **kw))
        except Exception:
            return False

    fc.flag_one_off_base = _guard(detect_one_off, revenues, idx=3)
    fc.flag_structural_break = _guard(detect_structural_break, revenues)
    fc.flag_eps_one_off = bool(eps_values) and _guard(detect_one_off, eps_values, idx=3)
    fc.flag_eps_break = bool(eps_values) and _guard(detect_structural_break, eps_values)
    try:
        fc.flag_stale_data, _staleness_pen = _staleness_penalty(prev_q_end)
    except Exception:
        fc.flag_stale_data, _staleness_pen = False, 0

    # 5. Confidence: MAPE-calibrated when possible, heuristic otherwise.
    growths_pct: list[float] = []
    if len(revenues) >= 5:
        for i in range(4, min(len(revenues), 8)):
            if revenues[i - 4] is not None and revenues[i] is not None and abs(revenues[i]) > 1e-9:
                growths_pct.append((revenues[i - 4] - revenues[i]) / abs(revenues[i]) * 100.0)
    heuristic = _confidence(len(growths_pct), growths_pct)

    # Bonus for having more history + more ensemble members.
    if fc.n_quarters >= 12:
        heuristic = min(100, heuristic + 10)
    if fc.n_models_rev >= 3:
        heuristic = min(100, heuristic + 5)

    # Guardrail penalty describes the CURRENT data, so it applies to the final
    # confidence whatever its source (mape/backtest/heuristic), not just the
    # heuristic fallback.
    guard_pen = 0
    if fc.flag_one_off_base:
        guard_pen += 25
    if fc.flag_structural_break:
        guard_pen += 25
    if _staleness_pen:
        guard_pen += -int(_staleness_pen)

    try:
        mape, n_graded = symbol_mape(sym)
    except Exception:
        mape, n_graded = None, 0
    fc.historical_mape_pct = mape
    fc.n_graded = n_graded

    bt_mape = fc.backtest_mape_pct

    if mape is not None and n_graded >= 3:
        # Realized accuracy from graded predictions is the gold standard.
        mape_conf = _mape_to_conf(mape)
        if n_graded >= 6:
            fc.confidence = mape_conf
            fc.confidence_source = "mape"
        else:
            # Thin realized history: weight decreases toward backtest/heuristic as n_graded shrinks.
            # n_graded=3-4: 50% mape + 50% backtest (most conservative)
            # n_graded=5:   55% mape + 45% backtest
            # n_graded=6:   60% mape + 40% backtest (original blend)
            mape_weight = 0.5 + 0.02 * (n_graded - 3)  # Linear interpolation [0.5, 0.6)
            other = _mape_to_conf(bt_mape) if bt_mape is not None else heuristic
            fc.confidence = int(round(mape_weight * mape_conf + (1 - mape_weight) * other))
            fc.confidence_source = "blended"
    elif bt_mape is not None:
        # No realized track record yet, but we backtested the models on this
        # symbol's own history -- far more honest than the depth heuristic.
        fc.confidence = _mape_to_conf(bt_mape)
        fc.confidence_source = "backtest"
    else:
        fc.confidence = heuristic
        fc.confidence_source = "heuristic"

    if guard_pen:
        fc.confidence = max(0, fc.confidence - guard_pen)

    # --- backtest-quality adjustments -----------------------------------
    # A low MAPE alone is not evidence of skill: on a flat series even a
    # constant forecast scores well. We therefore compare against the naive
    # "same quarter last year" baseline and de-rate projections that add no
    # value, are systematically biased, or whose interval is mis-calibrated.
    _bt_notes: list[str] = []
    _skill = fc.backtest_skill_pct
    if _skill is not None:
        if _skill <= 0:
            fc.confidence = min(fc.confidence, 40)
            _bt_notes.append("no skill vs naive")
        elif _skill < 10:
            fc.confidence = min(fc.confidence, 65)
        elif _skill >= 30:
            fc.confidence = min(100, fc.confidence + 5)

    if fc.n_backtest_folds and fc.n_backtest_folds < 3 and fc.confidence_source == "backtest":
        # 1-2 scored quarters is an anecdote, not a track record.
        fc.confidence = min(fc.confidence, 55)
        _bt_notes.append(f"thin backtest ({fc.n_backtest_folds} folds)")

    if fc.backtest_band_hit_pct is not None and fc.n_backtest_folds >= 4:
        if fc.backtest_band_hit_pct < 40:
            fc.confidence = max(0, fc.confidence - 10)
            _bt_notes.append("band too narrow")
        elif fc.backtest_band_hit_pct > 95:
            _bt_notes.append("band very wide")

    _bias = fc.backtest_bias_pct
    _folds = int(fc.n_backtest_folds or 0)
    if _bias is not None and _folds >= 3:
        bias_abs = abs(_bias)
        if bias_abs >= 15:
            fc.confidence = max(0, fc.confidence - 8)
            _bt_notes.append(
                "over-forecasts" if _bias > 0 else "under-forecasts")
        elif bias_abs >= 8:
            # Smaller but meaningful bias penalty (5-15% range)
            fc.confidence = max(0, fc.confidence - 4)
            _bt_notes.append(
                f"slight bias ({'+' if _bias > 0 else ''}{_bias:.0f}%)")
        elif bias_abs >= 5:
            # Micro penalty for very small but detectable bias
            fc.confidence = max(0, fc.confidence - 1)
            _bt_notes.append(f"minor bias {_bias:+.0f}%")

    if fc.flag_eps_one_off or fc.flag_eps_break:
        fc.confidence = max(0, fc.confidence - 10)

    # EPS accuracy: revenue backtest alone overstates confidence when EPS
    # (half the Result Edge weight) is unpredictable.
    if fc.n_eps_backtest_folds >= 3:
        if fc.eps_backtest_skill_pct is not None and fc.eps_backtest_skill_pct <= 0:
            fc.confidence = max(0, fc.confidence - 10)
            _bt_notes.append("EPS no skill vs naive")
        elif fc.eps_backtest_mape_pct is not None and fc.eps_backtest_mape_pct >= 50:
            fc.confidence = max(0, fc.confidence - 5)
            _bt_notes.append(f"EPS backtest MAPE {fc.eps_backtest_mape_pct:.0f}%")

    # Note field: surface guardrail warnings so the user sees them at a glance.
    notes = []
    if fc.flag_stale_data:
        notes.append("stale filings")
    if fc.flag_one_off_base:
        notes.append("one-off base quarter")
    if fc.flag_structural_break:
        notes.append("structural break")
    if fc.flag_eps_one_off:
        notes.append("EPS one-off base")
    if fc.flag_eps_break:
        notes.append("EPS break")
    if not any([fc.prev_revenue_cr, fc.prev_eps, fc.predicted_revenue_cr]):
        notes.append("incomplete data")
    notes.extend(_bt_notes)

    fc.confidence_base = fc.confidence
    fc.note_base = "; ".join(notes)
    fc.quarter_check_ready = True
    return _apply_quarter_check(fc)


def _apply_quarter_check(fc: "ResultForecast") -> "ResultForecast":
    """
    (Re)apply the announce-date-dependent quarter check on top of the stored
    base confidence/note. Idempotent: call again whenever announce_date changes
    (cache refresh, Phase-1 override) so flag, confidence and note stay in sync.
    """
    if not fc.quarter_check_ready:
        return fc   # stub / no-data row: keep its own note untouched
    fc.quarter_mismatch = _quarter_gap(fc.prev_q_end, fc.announce_date) or ""
    conf = fc.confidence_base
    notes = [fc.note_base] if fc.note_base else []
    if fc.quarter_mismatch == "reported":
        conf = min(conf, 20)
        notes.insert(0, "announced quarter already in data")
    elif fc.quarter_mismatch == "missing":
        conf = max(0, conf - 20)
        notes.insert(0, "a quarter is missing from source")
    fc.confidence = conf
    fc.note = "; ".join(notes)
    return fc


def _note_source_switch(fc: "ResultForecast", prev: dict) -> None:
    """
    Screener (consolidated-first) and MoneyControl can report different bases;
    a switch vs the previous cached row shifts the baseline. Note it, and trim
    confidence for a known consolidated<->standalone switch. Runs BEFORE the
    prediction is logged so the log matches what is displayed.
    """
    prev_src = str(prev.get("financials_source") or "")
    prev_basis = str(prev.get("financials_basis") or "")
    switches = []
    if prev_src and fc.financials_source and prev_src != fc.financials_source:
        switches.append(f"source switched from {prev_src}")
    if prev_basis and fc.financials_basis and prev_basis != fc.financials_basis:
        switches.append(f"basis switched {prev_basis}->{fc.financials_basis}")
        fc.confidence_base = max(0, fc.confidence_base - 10)
    if not switches:
        return
    fc.note_base = "; ".join([fc.note_base] + switches if fc.note_base else switches)
    if fc.quarter_check_ready:
        _apply_quarter_check(fc)
    else:
        fc.note = "; ".join([fc.note] + switches if fc.note else switches)


def _source_basis(sym: str, source: str) -> str:
    """Basis tag of a source's (disk-cached) quarterly rows, or ''."""
    fn = {"mc": _mc_quarterly, "moneycontrol": _mc_quarterly,
          "screener": _screener_quarterly}.get((source or "").strip().lower())
    try:
        q = fn(sym) if fn else None
        return str((q or [{}])[0].get("basis") or "")
    except Exception:
        return ""


def _beat_stats(quarters: list[dict] | None, n: int = 8) -> tuple[float | None, int]:
    """% of the last `n` graded quarters that beat MC consensus (EPS, else revenue)."""
    calls = []
    for q in (quarters or [])[:n]:
        c = q.get("eps_beat") or q.get("rev_beat")
        if c in ("beat", "inline", "miss"):
            calls.append(c)
    if len(calls) < 4:
        return None, len(calls)
    return round(100.0 * calls.count("beat") / len(calls), 1), len(calls)


def _attach_beat_history(fc: "ResultForecast", state: "_ScanState | None" = None) -> None:
    """Consensus beat-rate from MoneyControl (warm cache during scans)."""
    st = state or _ScanState(_MC_MODE)
    if st.mc_mode == "never":
        return
    try:
        rate, n = _beat_stats(_mc_quarterly(fc.symbol))
    except Exception:
        rate, n = None, 0
    fc.beat_rate_pct, fc.n_beat_quarters = rate, n


_PRICE_MAX_AGE_S = 3 * 86400


def _price_return_20d(sym: str) -> float | None:
    """20-session return from the swing scanner's OHLCV cache (no network)."""
    try:
        import data_cache
        p = data_cache._path(sym)
        if not p.exists() or time.time() - p.stat().st_mtime > _PRICE_MAX_AGE_S:
            return None
        try:
            df = pd.read_parquet(p)
        except Exception:
            df = pd.read_pickle(p)
        close = df["Close"]
        if isinstance(close, pd.DataFrame):
            close = close.iloc[:, 0]
        close = pd.to_numeric(close, errors="coerce").dropna()
        if len(close) < 21 or float(close.iloc[-21]) <= 0:
            return None
        return round((float(close.iloc[-1]) / float(close.iloc[-21]) - 1) * 100, 1)
    except Exception:
        return None


_SECTOR_MAX_AGE_S = 3 * 86400


def _fresh_sector_outlooks() -> list:
    """Sector snapshot from disk, or [] if missing/older than 3 days."""
    try:
        import sector_trends
        from datetime import datetime as _dt
        outs, ts = sector_trends.load_state()
        if not outs or not ts:
            return []
        age = (_dt.now() - _dt.fromisoformat(str(ts))).total_seconds()
        return list(outs) if 0 <= age <= _SECTOR_MAX_AGE_S else []
    except Exception:
        return []


def _sector_signal(sym: str, state: "_ScanState | None" = None) -> tuple[str, float | None]:
    """(sector index, month bull score) from cached sector lookups (no network)."""
    try:
        import sector_lookup
        import sector_trends
        yf_sector = sector_lookup._load_cache().get(sym)
        outlooks = state.sector_outlooks() if state else _fresh_sector_outlooks()
        tw = sector_trends.sector_tailwind(yf_sector, outlooks, "month") if outlooks else None
        if tw and tw.get("score") is not None:
            return str(tw.get("index") or ""), float(tw["score"])
    except Exception:
        pass
    return "", None


def _attach_market_signals(fc: "ResultForecast", state: "_ScanState | None" = None) -> None:
    """Refresh price run-up and sector tailwind (cheap, disk-only)."""
    fc.price_ret_20d_pct = _price_return_20d(fc.symbol)
    fc.sector_index, fc.sector_score = _sector_signal(fc.symbol, state)


def _runup_stats(sym: str) -> dict | None:
    try:
        import runup_history
        return runup_history.runup_stats(sym)
    except Exception:
        return None


def _attach_runup_history(fc: "ResultForecast") -> None:
    """Past pre-announcement run-ups (NSE dates + Yahoo prices, cached 7d)."""
    st = _runup_stats(fc.symbol) or {}
    fc.past_runup_avg_pct = st.get("avg_pct")
    fc.past_runup_excess_pct = st.get("avg_excess_pct")
    fc.past_runup_hit_pct = st.get("hit_pct")
    fc.n_past_runups = int(st.get("n") or 0)


def _quarters_from_source(sym: str, source: str):
    """
    Fetch quarterly (revenues, eps, prev_q_end, prev_net_income) for a SPECIFIC
    source, bypassing the normal Screener<->MC preference chain. Used by
    the per-symbol source-comparison view. Returns None if that source has no
    usable data.
    """
    source = (source or "").strip().lower()
    if source in ("moneycontrol", "mc"):
        try:
            q = _mc_quarterly(sym)
        except Exception:
            q = None
        if q and len(q) >= 5:
            return ([x.get("revenue_cr") for x in q],
                    [x.get("eps") for x in q],
                    q[0].get("quarter_end"), q[0].get("net_profit_cr"))
        return None
    if source == "screener":
        try:
            q = _screener_quarterly(sym)
        except Exception:
            q = None
        if q and len(q) >= 5:
            return ([x.get("revenue_cr") for x in q],
                    [x.get("eps") for x in q],
                    q[0].get("quarter_end"), q[0].get("net_profit_cr"))
        return None
    return None


def forecast_from_source(sym: str, source: str) -> "ResultForecast | None":
    """
    Compute a ResultForecast for `sym` forcing a specific financials `source`
    ("MoneyControl" | "Screener"). Does NOT read/write the shared
    per-symbol cache and does NOT log the prediction -- it's purely for the
    side-by-side source-comparison debug view. Returns None if the source has
    no usable quarterly data.
    """
    sym = sym.strip().upper()
    data = _quarters_from_source(sym, source)
    if not data:
        return None
    revenues, eps_values, prev_q_end, prev_np = data

    canonical = {"mc": "MoneyControl", "moneycontrol": "MoneyControl",
                 "screener": "Screener"}.get(
                     (source or "").strip().lower(), source)
    fc = ResultForecast(symbol=sym, financials_source=canonical, prev_q_end=prev_q_end,
                        financials_basis=_source_basis(sym, source))
    if revenues:
        fc.prev_revenue_cr = revenues[0]
    if eps_values:
        fc.prev_eps = eps_values[0]
    fc.prev_net_income_cr = prev_np

    # Announce date (shared across sources -- purely informational here).
    try:
        d_iso = nse_next_result_date(sym)
        fc.announce_date = d_iso
        if d_iso:
            fc.days_away = (date.fromisoformat(d_iso) - date.today()).days
    except Exception:
        pass

    _populate_forecast(fc, sym, revenues, eps_values, prev_q_end)
    _attach_beat_history(fc)
    _attach_market_signals(fc)
    return fc


# ---------------------------------------------------------------- public API
def _cached_forecast_usable(data: dict, mc_mode: str | None = None) -> bool:
    """
    Decide whether a cached ResultForecast matches the current financial-source
    preference.

    Without this guard, a row computed earlier from a disabled source
    confidence) can be reused even after the user enables MoneyControl, hiding
    a much stronger MC/Screener recomputation. This was the INDIANB A ->
    neutral gap.
    """
    src = str((data or {}).get("financials_source") or "")
    mode = (mc_mode or _MC_MODE or "never").lower()

    # Yahoo is disabled; only MC/Screener cache entries are considered valid.
    if src not in ("MoneyControl", "Screener"):
        return False

    # If MC is disabled, don't reuse a MoneyControl row; recompute via
    # Screener only so the displayed source matches the selected mode.
    if mode == "never" and src == "MoneyControl":
        return False

    return True


def _refresh_announce(fc: "ResultForecast") -> "ResultForecast":
    """
    Re-anchor a (possibly cached) forecast's announce date on TODAY.

    The financials in a cached row stay valid for 12h, but `days_away` was
    computed when the row was written. A row cached yesterday for a company
    announcing today would still say `Days = 1` and sort/filter as "tomorrow",
    which is exactly why same-day results went missing from the table.
    We therefore always re-read the (cheap, in-memory) NSE map and recompute
    `days_away` against today's date.
    """
    try:
        live = nse_next_result_date(fc.symbol)
    except Exception:
        live = None
    if live:
        fc.announce_date = live
        fc.announce_source = "NSE"
    if fc.announce_date:
        try:
            fc.days_away = (date.fromisoformat(fc.announce_date) - date.today()).days
        except Exception:
            fc.days_away = None
    return _apply_quarter_check(fc)


def forecast_symbol(sym: str, use_cache: bool = True,
                    state: "_ScanState | None" = None) -> ResultForecast:
    """Cached per-symbol forecast (financials cached; announce date always fresh)."""
    sym = sym.strip().upper()
    row = _load_cache().get(sym)
    prev_src = str(((row or {}).get("data") or {}).get("financials_source") or "")
    if use_cache and row and _fresh(row):
        try:
            data = row["data"]
            if _cached_forecast_usable(data, state.mc_mode if state else None):
                fc = ResultForecast(**data)
                if fc.quarter_check_ready:
                    _attach_market_signals(fc, state)   # price/sector move intraday
                    if not fc.n_past_runups:
                        _attach_runup_history(fc)       # rows cached before run-ups
                return _refresh_announce(fc)
        except Exception:
            pass

    try:
        fc = _compute_symbol(sym, state)
    except Exception as e:
        fc = ResultForecast(symbol=sym, note=f"error: {e}")

    # Don't let a transient miss overwrite the last good row (it is never
    # reused anyway, and would erase the source-switch history).
    if fc.financials_source or not prev_src:
        _cache_put(sym, {"v": _CACHE_SCHEMA, "ts": time.time(), "data": fc.to_dict()})
        _save_cache()
    return fc


def _cheap_announce(sym: str, allow_yahoo: bool = False) -> tuple[str | None, str]:
    """
    Cheap phase-1 lookup: only fetches the announce date from NSE, not financials.
    Returns (iso_date, source). NSE map is already primed by caller.

    `allow_yahoo` is ignored and kept only for call-site compatibility.
    """
    sym = sym.strip().upper()
    try:
        d = nse_next_result_date(sym)
        if d:
            return d, "NSE"
    except Exception:
        pass
    return None, ""


def upcoming_results(
    symbols: Iterable[str],
    days_ahead: int = 15,
    include_today: bool = True,
    max_workers: int = 16,
    progress_cb=None,
    use_yahoo_dates: str = "never",
    use_moneycontrol: str = "always",
    refresh_financials: bool = False,
    phase2_timeout_s: float | None = 300.0,

) -> pd.DataFrame:
    """
    Return a DataFrame of symbols whose next earnings announce date is within
    `days_ahead` calendar days from today (or from tomorrow when
    `include_today=False`). Sorted by soonest.

    `use_yahoo_dates` is deprecated and ignored. Announce dates are sourced
    from NSE calendar only.

    Two-phase to keep scans fast:
      Phase 1 (cheap):   NSE announce dates (single HTTP call primes the whole
                         map).
      Phase 2 (expensive): full MC/Screener financials + ensemble forecast,
                           **only for symbols that passed the window filter.**

    If `refresh_financials` is True, bypass the 12h per-symbol forecast cache
    and recompute financial source selection. This is useful when old cached
    rows show a disabled source even though Screener/MC is now available.

    Screener has a per-scan circuit breaker: after 2 consecutive unreachable
    results we stop calling it for the rest of this scan (huge speed-up when
    the network is blocking screener.in).
    """
    # Prime the NSE calendar once (single HTTP call).
    nse_map: dict[str, str] = {}
    try:
        # Force a fresh NSE refresh when same-day rows are in scope so today's
        # announcements don't stay hidden behind the 6h cache window -- but at
        # most every _NSE_FORCE_MIN_INTERVAL_S, so rapid re-scans stay cheap.
        global _NSE_LAST_FORCED
        force = bool(include_today) and (time.time() - _NSE_LAST_FORCED) >= _NSE_FORCE_MIN_INTERVAL_S
        nse_map = refresh_nse_calendar(force=force) or {}
        if force and nse_map:
            _NSE_LAST_FORCED = time.time()
    except Exception:
        pass

    syms = [s.strip().upper() for s in symbols if s and s.strip()]
    syms = list(dict.fromkeys(syms))
    total = len(syms)
    if total == 0:
        return _empty_df()

    # -------- Phase 1: cheap announce-date scan ---------------------------
    today = date.today()
    window_start = today if include_today else (today + timedelta(days=1))
    horizon = today + timedelta(days=int(days_ahead))

    date_map: dict[str, tuple[str, str]] = {}
    # Prefer the freshly refreshed NSE map directly so same-day rows cannot be
    # lost behind the per-symbol memo layer.
    for sym in syms:
        iso = nse_map.get(sym)
        if iso:
            date_map[sym] = (iso, "NSE")

    missing_syms = [s for s in syms if s not in date_map]
    phase1_label = "Phase 1/2 · NSE calendar"
    if progress_cb:
        try:
            progress_cb(0, total, phase1_label)
        except Exception:
            pass

    # Fallback lookup only for symbols missing from the refreshed map. This is
    # an in-memory dict lookup, so a thread pool would only add overhead.
    for sym in missing_syms:
        iso, src = _cheap_announce(sym)
        if iso:
            date_map[sym] = (iso, src)
    if progress_cb and missing_syms:
        try:
            progress_cb(len(missing_syms), len(missing_syms), phase1_label)
        except Exception:
            pass

    # Filter to the window BEFORE running expensive financial fetches.
    in_window: list[str] = []
    for sym, (iso, _src) in date_map.items():
        try:
            d = date.fromisoformat(iso)
        except Exception:
            continue
        if window_start <= d <= horizon:
            in_window.append(sym)

    # -------- Phase 2: full forecast only for in-window symbols -----------
    # Seed rows with date-only stubs from Phase 1. If Phase 2 completes for a
    # symbol, we replace the stub with the full forecast. If Phase 2 times out
    # on a slow network (MC hangs on corporate proxies), the calendar
    # still shows the announce dates instead of returning empty -- which used
    # to produce the misleading "No stocks scheduled" banner even when NSE
    # clearly had 100+ upcoming events.
    rows: list[ResultForecast] = []
    row_by_sym: dict[str, ResultForecast] = {}
    for sym in in_window:
        iso, src = date_map.get(sym, (None, ""))
        stub = ResultForecast(
            symbol=sym,
            announce_date=iso,
            announce_source=src,
            note="pending (Phase 2 not yet complete)",
        )
        if iso:
            try:
                stub.days_away = (date.fromisoformat(iso) - today).days
            except Exception:
                stub.days_away = None
        row_by_sym[sym] = stub
        rows.append(stub)

    phase2_timed_out = False
    n_phase2_ok = 0
    _mc_disabled_by_user = False
    _mc_disabled_by_probe = False
    _mc_probe_ok = True
    if in_window:
        # Per-scan source state (MC mode + Screener breaker). The module
        # global is still updated for ad-hoc callers such as app.py's
        # _load_history() backtest view.
        global _MC_MODE
        _MC_MODE = (use_moneycontrol or "never").lower()
        scan = _ScanState(_MC_MODE)
        _mc_disabled_by_user = (scan.mc_mode == "never")

        if scan.mc_mode in ("auto", "always"):
            try:
                _mc_reset_for_scan()
            except Exception:
                pass

        # MC pre-flight probe. If the corporate network blocks
        # api.moneycontrol.com we don't want every Phase-2 worker to pay
        # multiple per-symbol HTTP timeouts before the internal breaker
        # trips. Same trick used for Screener below.
        if scan.mc_mode in ("auto", "always"):
            try:
                from moneycontrol_client import probe as _mc_probe
                if not _mc_probe(timeout=3.0):
                    _mc_disabled_by_probe = True
                    _mc_probe_ok = False
                    if progress_cb:
                        try:
                            progress_cb(0, len(in_window),
                                        "MoneyControl probe failed -- skipping warm-up; "
                                        "will still try MC in Phase 2")
                        except Exception:
                            pass
            except Exception:
                pass

        # MoneyControl is backed by a fast JSON API. Warm the cache serially
        # FIRST so Phase-2 threads mostly hit disk cache and we stay polite
        # to MC's public endpoints.
        if scan.mc_mode in ("auto", "always") and _mc_probe_ok:
            mc_label = f"MoneyControl warm-up ({len(in_window)} symbols)"
            if progress_cb:
                try:
                    progress_cb(0, len(in_window), mc_label)
                except Exception:
                    pass
            try:
                _mc_warm_symbols(
                    in_window,
                    progress_cb=(lambda d, t, _lab=mc_label:
                                 progress_cb(d, t, _lab) if progress_cb else None),
                )
            except Exception:
                pass
            finally:
                # Free the Chromium instance before Phase 2 threads spin up.
                try:
                    _mc_shutdown()
                except Exception:
                    pass

        done = 0
        n = len(in_window)

        # One-shot Screener reachability probe. If screener.in is blocked/slow on
        # this network, disable it up front so all Phase-2 workers skip straight
        # to MC/disabled quickly instead of each burning ~tens of seconds on
        # timeouts (this was
        # the "Phase 2 · 0/N stuck for minutes" symptom).
        try:
            from screener_client import probe as _screener_probe
            if not _screener_probe(timeout=4.0):
                scan.disable_screener()
        except Exception:
            scan.disable_screener()

        # Do not hard-skip Phase 2 just because a source probe failed. Probes
        # are allowed to be false negatives on corporate networks; per-symbol
        # workers are cheap when both sources are unavailable and can still use
        # disk cache or a source whose probe failed incorrectly.

        phase2_label = f"Phase 2/2 · financials for {n} in-window symbols"
        if progress_cb:
            try:
                progress_cb(0, n, phase2_label)
            except Exception:
                pass

        # Bounded, non-blocking Phase 2: we wait at most `phase2_timeout_s`
        # seconds total. This guarantees the scan ALWAYS returns and the bar
        # keeps moving even if a data source hangs on a blocked network -- the
        # old code could sit at "0/N" for minutes waiting on stuck sockets.
        import concurrent.futures as _cf
        budget = float(phase2_timeout_s) if phase2_timeout_s else None
        _t0 = time.time()
        ex = ThreadPoolExecutor(max_workers=max_workers)
        try:
            futures = {ex.submit(forecast_symbol, s, not refresh_financials, scan): s
                       for s in in_window}
            pending = set(futures)
            while pending:
                remaining = None if budget is None else max(0.1, budget - (time.time() - _t0))
                just_done, pending = _cf.wait(
                    pending, timeout=remaining, return_when=_cf.FIRST_COMPLETED)
                if not just_done:
                    # Time budget exhausted -- stop waiting on stuck symbols.
                    phase2_timed_out = True
                    if progress_cb:
                        try:
                            progress_cb(done, n, phase2_label + " · time budget reached")
                        except Exception:
                            pass
                    break
                for fut in just_done:
                    done += 1
                    sym = futures[fut]
                    try:
                        fc = fut.result()
                        # Phase-1 announce data is authoritative for THIS scan
                        # (fresh NSE map + today's date). A cached forecast row
                        # can carry a stale date/days_away, which previously
                        # made same-day (Days = 0) events show up as "1 day
                        # away" or drop out of the window entirely.
                        _iso, _src = date_map.get(sym, (None, ""))
                        if _iso:
                            fc.announce_date = _iso
                            fc.announce_source = _src or fc.announce_source
                            try:
                                fc.days_away = (date.fromisoformat(_iso) - today).days
                            except Exception:
                                pass
                            _apply_quarter_check(fc)
                        # Replace the date-only stub with the full forecast.
                        stub = row_by_sym.get(sym)
                        if stub is not None:
                            try:
                                idx = rows.index(stub)
                                rows[idx] = fc
                            except ValueError:
                                rows.append(fc)
                            row_by_sym[sym] = fc
                        else:
                            rows.append(fc)
                        n_phase2_ok += 1
                    except Exception:
                        pass
                    if progress_cb:
                        try:
                            elapsed = time.time() - _t0
                            median_per = elapsed / max(1, done)
                            eta = median_per * (n - done)
                            progress_cb(
                                done, n,
                                f"{phase2_label}  \u00b7  "
                                f"elapsed {elapsed:0.0f}s  \u00b7  "
                                f"~{median_per:0.1f}s/symbol  \u00b7  "
                                f"ETA {eta:0.0f}s"
                            )
                        except Exception:
                            pass
        finally:
            # Don't block on stuck workers; cancel any that never started.
            try:
                ex.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                ex.shutdown(wait=False)
            # Persist whatever Phase 2 managed to compute (throttled writes
            # mean the last few symbols may still be in memory only).
            try:
                _save_cache(force=True)
            except Exception:
                pass

        if phase2_timed_out:
            # Make unfinished rows self-explanatory: their workers keep running
            # in the background and cache results, so a re-scan fills them in.
            for r in rows:
                if r.note.startswith("pending (Phase 2"):
                    r.note = "pending: scan time limit reached -- re-run scan to fill"

    rows.sort(key=lambda r: (r.days_away if r.days_away is not None else 9999, r.symbol))
    df = _rows_to_df(rows)
    # Attach diagnostics so the UI can distinguish "no announce dates" (a real
    # off-season empty) from "Phase 2 timed out" (a network / budget issue).
    try:
        df.attrs["phase1_in_window"] = len(in_window)
        df.attrs["phase2_completed"] = int(n_phase2_ok)
        df.attrs["phase2_timed_out"] = bool(phase2_timed_out)
        df.attrs["nse_map_size"] = len(nse_map)
        df.attrs["today"] = today.isoformat()
        df.attrs["include_today"] = bool(include_today)
        df.attrs["n_today"] = int(sum(1 for r in rows if r.days_away == 0))
        if _mc_disabled_by_probe:
            df.attrs["mc_probe_failed"] = True
        df.attrs["mc_disabled_by_user"] = bool(_mc_disabled_by_user)
        df.attrs["edge_calibration"] = dict(_EDGE_CALIB.get("detail") or {})
    except Exception:
        pass
    return df


def compute_result_edge(r) -> tuple[int | None, str, str]:
    """
    Pre-result opportunity score (0-100).

    Goal: shortlist companies that *may* publish a strong upcoming result
    before the market has the print in hand. This is not a buy signal; it
    combines fundamentals momentum + projected growth + data quality +
    guardrails into a sortable watchlist score.

    Rows without any projection (Phase 2 pending/timed out, no data) get
    edge None and a "—" grade instead of a misleading "Avoid / weak".
    Backtest skill and bias are NOT scored here: they already shape
    `confidence`, which is scored below.
    """
    if r.predicted_revenue_cr is None and r.predicted_eps is None:
        pending = "pending" in (r.note or "")
        return None, ("— pending" if pending else "— no forecast"), (r.note or "")[:80]

    score = 40
    reasons: list[str] = []

    def _add_growth(label: str, val, pos1=5, pos2=10, pos3=20, weight=1.0):
        nonlocal score
        try:
            x = float(val)
        except Exception:
            return
        if x >= pos3:
            score += int(18 * weight)
            reasons.append(f"{label} +{x:.0f}%")
        elif x >= pos2:
            score += int(12 * weight)
            reasons.append(f"{label} +{x:.0f}%")
        elif x >= pos1:
            score += int(6 * weight)
            reasons.append(f"{label} +{x:.0f}%")
        elif x <= -10:
            score -= int(12 * weight)
            reasons.append(f"{label} weak {x:.0f}%")

    # 1) Last reported quarter momentum (actuals already printed).
    _add_growth("YoY rev", r.yoy_revenue_growth_pct, weight=1.0)
    eps_w = 0.4 if (getattr(r, "flag_eps_one_off", False) or getattr(r, "flag_eps_break", False)) else 1.0
    _add_growth("YoY EPS", r.yoy_eps_growth_pct, weight=eps_w)

    # 2) Model-implied upcoming-quarter growth (weights scaled by how often
    #    each signal's direction was right on graded predictions).
    mults = _edge_mults()
    _add_growth("proj rev", r.predicted_revenue_growth_pct, pos1=3, pos2=8, pos3=15,
                weight=0.9 * mults.get("proj_rev", 1.0))
    _add_growth("proj EPS", r.predicted_eps_growth_pct, pos1=3, pos2=8, pos3=15,
                weight=0.9 * eps_w * mults.get("proj_eps", 1.0))

    # 2b) External signals: consensus beat history, sector, pre-result run-up.
    br = getattr(r, "beat_rate_pct", None)
    if br is not None:
        bw = mults.get("beat_rate", 1.0)
        if br >= 75:
            score += int(round(8 * bw))
            reasons.append(f"beats {br:.0f}%")
        elif br >= 50:
            score += int(round(4 * bw))
        elif br < 25:
            score -= int(round(6 * bw))
            reasons.append(f"misses often ({br:.0f}% beat)")
    ss = getattr(r, "sector_score", None)
    if ss is not None:
        sw = mults.get("sector", 1.0)
        if ss >= 60:
            score += int(round(4 * sw))
            reasons.append(f"sector tailwind ({getattr(r, 'sector_index', '') or '?'})")
        elif ss <= 40:
            score -= int(round(4 * sw))
            reasons.append("sector headwind")
    run = getattr(r, "price_ret_20d_pct", None)
    if run is not None:
        if run >= 15:
            score -= 6
            reasons.append(f"ran up {run:.0f}% (priced in?)")
        elif run <= -15:
            score -= 4
            reasons.append(f"down {abs(run):.0f}% into result")

    # 3) Data depth/source quality.
    if r.n_quarters >= 12:
        score += 8
        reasons.append("deep history")
    elif r.n_quarters >= 8:
        score += 5
    elif r.n_quarters < 5:
        score -= 12
        reasons.append("thin history")

    # 4) Projection confidence / calibration.
    if r.confidence >= 75:
        score += 12
        reasons.append("high conf")
    elif r.confidence >= 55:
        score += 6
    elif r.confidence < 35:
        score -= 10
        reasons.append("low conf")

    if r.confidence_source == "mape":
        score += 5

    # 5) Guardrails and timing.
    if r.flag_one_off_base:
        score -= 18
        reasons.append("one-off risk")
    if r.flag_structural_break:
        score -= 18
        reasons.append("break risk")
    if r.flag_stale_data:
        score -= 12
        reasons.append("stale")
    qm = getattr(r, "quarter_mismatch", "")
    if qm == "reported":
        score -= 25
        reasons.append("already reported")
    elif qm == "missing":
        score -= 12
        reasons.append("quarter gap")

    try:
        d = int(r.days_away) if r.days_away is not None else None
    except Exception:
        d = None
    if d is not None:
        # Sweet spot 3-21d (time to research and position); 2d is still
        # actionable; <=1d too close; >21d the setup can change before print.
        if 3 <= d <= 21:
            score += 4
            reasons.append(f"{d}d away")
        elif d == 2:
            score += 2
            reasons.append("2d away")
        elif d <= 1:
            score -= 4
            reasons.append("too close")
        else:
            reasons.append(f"{d}d away (far)")

    score = int(max(0, min(100, score)))
    if score >= 80:
        grade = "A+ pre-result watch"
    elif score >= 70:
        grade = "A watch"
    elif score >= 60:
        grade = "B possible"
    elif score >= 50:
        grade = "C neutral"
    else:
        grade = "Avoid / weak"

    reason_txt = "; ".join(reasons[:5])
    return score, grade, reason_txt


def _when_label(days_away) -> str:
    """Human label for the announce timing ('Today' / 'Tomorrow' / 'in 4d')."""
    try:
        d = int(days_away)
    except Exception:
        return ""
    if d < 0:
        return f"{abs(d)}d ago"
    if d == 0:
        return "\U0001F534 Today"
    if d == 1:
        return "Tomorrow"
    return f"in {d}d"


def _empty_df() -> pd.DataFrame:
    return pd.DataFrame(columns=_COLUMNS)


_COLUMNS = [
    "Symbol", "Announce", "When", "Src", "Days", "Fin Src", "Basis", "Qtrs",
    "Result Edge", "Result Grade", "Edge Reasons",
    "Prev Q End", "Prev Revenue (₹cr)", "Prev EPS",
    "YoY Rev %", "YoY EPS %",
    "Pred Revenue (₹cr)", "Pred Rev Range (₹cr)", "Pred Rev Growth %",
    "Pred EPS", "Pred EPS Range", "Pred EPS Growth %",
    "Models", "Flags",
    "Confidence", "Conf Basis", "MAPE %", "Backtest MAPE %",
    "Naive MAPE %", "Skill vs Naive %", "Band Hit %", "Dir Hit %", "Bias %",
    "BT Folds", "EPS BT MAPE %", "Beat Rate %", "20d Move %", "Sector Score",
    "Past Run-up %", "Run-up Hit %", "Run-ups",
    "Graded", "Note",
]


def _rows_to_df(kept: list["ResultForecast"]) -> pd.DataFrame:
    cols = list(_COLUMNS)
    if not kept:
        return pd.DataFrame(columns=cols)

    def _band(lo, hi):
        if lo is None or hi is None:
            return None
        return f"{lo:,.2f} \u2013 {hi:,.2f}"

    def _flags(r) -> str:
        f = []
        if r.flag_stale_data:
            f.append("STALE")
        if r.flag_one_off_base:
            f.append("ONE-OFF")
        if r.flag_structural_break:
            f.append("BREAK")
        if getattr(r, "flag_eps_one_off", False) or getattr(r, "flag_eps_break", False):
            f.append("EPS-NOISY")
        if getattr(r, "quarter_mismatch", ""):
            f.append("Q-" + r.quarter_mismatch.upper())
        return " · ".join(f) if f else ""

    def _models(r) -> str:
        if not r.member_rev_preds:
            return ""
        names = sorted(r.member_rev_preds.keys())
        weights = getattr(r, "member_rev_weights", None) or {}
        if weights:
            # Show each model with its inverse-MAPE weight, heaviest first, e.g.
            # "seasonal .40 / yoy .40 / regression .20".
            ordered = sorted(names, key=lambda n: weights.get(n, 0), reverse=True)
            return " / ".join(f"{n} {weights.get(n, 0):.2f}" for n in ordered)
        return "+".join(names)

    _result_edge = compute_result_edge

    def _row(r) -> dict:
        edge, grade, edge_reasons = _result_edge(r)
        return {
            "Symbol": r.symbol,
            "Announce": r.announce_date,
            "When": _when_label(r.days_away),
            "Src": r.announce_source or "?",
            "Days": r.days_away,
            "Fin Src": r.financials_source or "?",
            "Basis": {"consolidated": "Cons", "standalone": "SA"}.get(
                getattr(r, "financials_basis", ""), "?"),
            "Qtrs": r.n_quarters,
            "Result Edge": edge if edge is not None else float("nan"),
            "Result Grade": grade,
            "Edge Reasons": edge_reasons,
            "Prev Q End": r.prev_q_end,
            "Prev Revenue (₹cr)": r.prev_revenue_cr,
            "Prev EPS": r.prev_eps,
            "YoY Rev %": r.yoy_revenue_growth_pct,
            "YoY EPS %": r.yoy_eps_growth_pct,
            "Pred Revenue (₹cr)": r.predicted_revenue_cr,
            "Pred Rev Range (₹cr)": _band(r.predicted_revenue_low_cr, r.predicted_revenue_high_cr),
            "Pred Rev Growth %": r.predicted_revenue_growth_pct,
            "Pred EPS": r.predicted_eps,
            "Pred EPS Range": _band(r.predicted_eps_low, r.predicted_eps_high),
            "Pred EPS Growth %": r.predicted_eps_growth_pct,
            "Models": _models(r),
            "Flags": _flags(r),
            "Confidence": r.confidence,
            "Conf Basis": r.confidence_source,
            "MAPE %": r.historical_mape_pct,
            "Backtest MAPE %": r.backtest_mape_pct,
            "Naive MAPE %": r.backtest_naive_mape_pct,
            "Skill vs Naive %": r.backtest_skill_pct,
            "Band Hit %": r.backtest_band_hit_pct,
            "Dir Hit %": r.backtest_dir_hit_pct,
            "Bias %": r.backtest_bias_pct,
            "BT Folds": r.n_backtest_folds,
            "EPS BT MAPE %": r.eps_backtest_mape_pct,
            "Beat Rate %": getattr(r, "beat_rate_pct", None),
            "20d Move %": getattr(r, "price_ret_20d_pct", None),
            "Sector Score": getattr(r, "sector_score", None),
            # Avg 10-session move vs Nifty before past results (raw if no Nifty).
            "Past Run-up %": (r.past_runup_excess_pct if r.past_runup_excess_pct is not None
                              else r.past_runup_avg_pct),
            "Run-up Hit %": r.past_runup_hit_pct,
            "Run-ups": r.n_past_runups or None,
            "Graded": r.n_graded,
            "Note": r.note,
        }

    return pd.DataFrame([_row(r) for r in kept], columns=cols)


# ---------------------------------------------------------------- circuit breaker
# When Screener is being blocked (e.g. corp proxy), every call wastes ~2s on
# retries. After two consecutive *unreachable* results within a scan, disable
# Screener for the remainder of that scan. State lives on a per-scan object so
# concurrent or orphaned (timed-out) scans can't flip each other's settings.
from threading import Lock as _Lock  # noqa: E402

_SCREENER_MAX_FAILS = 2


class _ScanState:
    """Per-scan MoneyControl mode + Screener circuit breaker."""

    def __init__(self, mc_mode: str = "always"):
        self.mc_mode = (mc_mode or "never").lower()
        self._lock = _Lock()
        self._fails = 0
        self._disabled = False
        self._outlooks = None

    def sector_outlooks(self) -> list:
        """Fresh (<=3 days) sector snapshot, loaded from disk once per scan."""
        with self._lock:
            if self._outlooks is None:
                self._outlooks = _fresh_sector_outlooks()
            return self._outlooks

    def screener_available(self) -> bool:
        with self._lock:
            return not self._disabled

    def disable_screener(self) -> None:
        with self._lock:
            self._disabled = True

    def record_screener(self, reachable: bool) -> None:
        with self._lock:
            if reachable:
                self._fails = 0
            else:
                self._fails += 1
                if self._fails >= _SCREENER_MAX_FAILS:
                    self._disabled = True

