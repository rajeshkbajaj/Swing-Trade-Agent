"""Compute swing-trade indicators and score per symbol."""
from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock

import pandas as pd
import yfinance as yf

import config
import data_cache
import earnings
import fundamentals
import scoring
from config import (
    HISTORY_INTERVAL,
    HISTORY_PERIOD,
    STOP_LOSS_ATR_MULT,
    TARGET_ATR_MULT,
)


@dataclass
class StockScore:
    symbol: str
    score: int
    price: float
    stop_loss: float
    target: float
    risk_reward: float
    confidence: str = "Low"
    qty: int = 0
    technical_score: int = 0
    fundamental_score: int | None = None
    market_cap_cr: float | None = None
    trailing_pe: float | None = None
    roe_pct: float | None = None
    debt_to_equity: float | None = None
    ret_63: float | None = None       # 63-day return; used by sector-RS ranker
    sector: str | None = None         # tagged by caller (optional)
    ml_prob: float | None = None      # meta-labeler probability of a win
    reasons: list[str] = field(default_factory=list)
    fundamental_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "symbol": self.symbol,
            "score": self.score,
            "price": self.price,
            "stop_loss": self.stop_loss,
            "target": self.target,
            "risk_reward": self.risk_reward,
            "confidence": self.confidence,
            "qty": self.qty,
            "technical_score": self.technical_score,
            "fundamental_score": self.fundamental_score,
            "market_cap_cr": self.market_cap_cr,
            "trailing_pe": self.trailing_pe,
            "roe_pct": self.roe_pct,
            "debt_to_equity": self.debt_to_equity,
            "ret_63": self.ret_63,
            "sector": self.sector,
            "ml_prob": self.ml_prob,
            "reasons": self.reasons,
            "fundamental_reasons": self.fundamental_reasons,
        }


# ------------------------- Benchmark (relative strength) -------------------------
_benchmark_lock = Lock()
_benchmark_return: float | None = None
_benchmark_loaded = False
_benchmark_close: pd.Series | None = None


def _load_benchmark() -> pd.DataFrame | None:
    """Load (and cache) the NIFTY benchmark OHLCV for relative-strength scoring."""
    df = data_cache.load(config.BENCHMARK_SYMBOL)
    if df is None:
        df = yf.download(
            config.BENCHMARK_SYMBOL, period=HISTORY_PERIOD,
            interval=HISTORY_INTERVAL, progress=False, auto_adjust=False,
        )
        if df is not None and isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        data_cache.save(config.BENCHMARK_SYMBOL, df)
    return df


def benchmark_close() -> pd.Series | None:
    """NIFTY close series, cached for the process (used for relative strength)."""
    global _benchmark_close
    with _benchmark_lock:
        if _benchmark_close is not None:
            return _benchmark_close
        try:
            df = _load_benchmark()
            if df is not None and "Close" in df:
                _benchmark_close = df["Close"]
        except Exception:
            _benchmark_close = None
        return _benchmark_close


def _download(symbol: str) -> pd.DataFrame | None:
    """Download daily OHLCV from Yahoo Finance (NSE suffix `.NS`), with cache."""
    cached = data_cache.load(symbol)
    if cached is not None and len(cached) >= 60:
        return cached

    df = yf.download(
        f"{symbol}.NS",
        period=HISTORY_PERIOD,
        interval=HISTORY_INTERVAL,
        progress=False,
        auto_adjust=False,
    )
    if df is None or df.empty or len(df) < 60:
        return None
    # yfinance sometimes returns MultiIndex columns - flatten if needed.
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    data_cache.save(symbol, df)
    return df


def drop_forming_bar(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """
    Remove today's still-forming daily candle so scoring is stable intraday.

    Yahoo's `interval=1d` feed appends an in-progress bar during market hours;
    its OHLCV keeps changing until the session settles, which makes indicator
    values (and the ML probability) drift on every re-scan. We drop the last
    row when BOTH:
      * its date == today's IST date, AND
      * the current IST time is before MARKET_CLOSE_IST_HOUR (bar not final yet).
    After the close the bar is final and kept. Controlled by
    config.SCORE_ON_COMPLETED_BARS (fail-open: returns df unchanged on any issue).
    """
    if df is None or df.empty:
        return df
    if not getattr(config, "SCORE_ON_COMPLETED_BARS", True):
        return df
    try:
        from datetime import datetime, timezone, timedelta
        ist = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(ist)
        last_ts = df.index[-1]
        last_date = getattr(last_ts, "date", lambda: None)()
        if last_date is None:
            return df
        close_hour = int(getattr(config, "MARKET_CLOSE_IST_HOUR", 16))
        session_settled = now_ist.hour >= close_hour
        if last_date == now_ist.date() and not session_settled:
            # Drop the still-forming bar; keep everything before it.
            if len(df) > 1:
                return df.iloc[:-1]
    except Exception:
        return df
    return df


def prefetch_history(symbols: list[str], chunk_size: int = 60,
                      progress_cb=None) -> int:
    """
    Batch-download OHLCV for many symbols in a few network calls and populate
    the cache. Returns the number of symbols newly fetched.

    Much faster than per-symbol downloads and far gentler on Yahoo's rate
    limits. Symbols already fresh in the cache are skipped.

    Optional `progress_cb(done, total, chunk_hint)` fires after every chunk so
    the UI can show "Downloading 120 / 500…" instead of a bar that appears
    frozen at 0% while big scans churn through 9-10 sequential chunks.
    """
    missing = [s for s in symbols if data_cache.load(s) is None]
    if not missing:
        if progress_cb:
            try: progress_cb(0, 0, "")
            except Exception: pass
        return 0

    fetched = 0
    total = len(missing)
    for i in range(0, total, chunk_size):
        chunk = missing[i : i + chunk_size]
        tickers = [f"{s}.NS" for s in chunk]
        if progress_cb:
            try:
                progress_cb(i, total,
                            f"{chunk[0]}\u2026{chunk[-1]}")
            except Exception:
                pass
        try:
            data = yf.download(
                tickers,
                period=HISTORY_PERIOD,
                interval=HISTORY_INTERVAL,
                progress=False,
                auto_adjust=False,
                group_by="ticker",
                threads=True,
            )
        except Exception:
            continue
        if data is None or data.empty:
            continue

        for sym, tkr in zip(chunk, tickers):
            try:
                if isinstance(data.columns, pd.MultiIndex):
                    if tkr not in data.columns.get_level_values(0):
                        continue
                    sub = data[tkr].dropna(how="all")
                else:
                    sub = data  # single-ticker fallback
                if sub is None or sub.empty or len(sub) < 60:
                    continue
                data_cache.save(sym, sub)
                fetched += 1
            except Exception:
                continue
    if progress_cb:
        try: progress_cb(total, total, "done")
        except Exception: pass
    return fetched


def _confidence(score: int) -> str:
    if score >= 80:
        return "High"
    if score >= 60:
        return "Medium"
    return "Low"


def _position_qty(price: float, stop_loss: float) -> int:
    """Shares to buy so that (entry - stop) loss == RISK_PER_TRADE_PCT of capital."""
    risk_per_share = price - stop_loss
    if risk_per_share <= 0:
        return 0
    risk_amount = config.ACCOUNT_SIZE * (config.RISK_PER_TRADE_PCT / 100.0)
    return int(risk_amount // risk_per_share)


def _position_qty_short(price: float, stop_loss: float) -> int:
    """Shares to short so that (stop - entry) loss == RISK_PER_TRADE_PCT of capital."""
    risk_per_share = stop_loss - price
    if risk_per_share <= 0:
        return 0
    risk_amount = config.ACCOUNT_SIZE * (config.RISK_PER_TRADE_PCT / 100.0)
    return int(risk_amount // risk_per_share)


def analyze(symbol: str, *, apply_regime: bool = False,
            apply_earnings_blackout: bool = False,
            sector: str | None = None,
            top_sectors: set[str] | None = None,
            ml_bundle: dict | None = None,
            skip_fundamentals: bool = False) -> StockScore | None:
    """
    Score a single symbol on a 0-100 swing-trade scale.

    Returns None if data is insufficient or the stock fails the quality gate.

    Optional pro filters (default OFF so existing scans stay unchanged):

      - apply_regime: skip if market regime is RISK_OFF; else apply the
        regime's size multiplier to `qty` and score penalty to the technical
        score before ranking.
      - apply_earnings_blackout: skip if the symbol's next earnings date
        falls inside the blackout window.
      - sector + top_sectors: if the symbol's sector is in the current
        top-tier set (see scoring.top_sectors_by_return), award the sector-RS
        bonus. Requires a two-pass flow to know top_sectors; single-pass
        callers pass neither and the boost is simply skipped.
      - ml_bundle: a loaded meta_labeler bundle {model, features, threshold}.
        If supplied, the meta-classifier scores the current setup and this
        function returns None when P(target-before-stop) < threshold. The
        probability is written to `StockScore.ml_prob`.
      - skip_fundamentals: SKIP the fundamentals overlay (no yfinance
        get_info, no Screener enrichment, no hard fundamental filter). The
        returned score is the pure technical score. Call `enrich_fundamentals`
        afterwards on the top picks to hydrate the fundamental fields and
        blend into the score. This is the fast path used by the live Scan --
        it avoids paying the fundamentals cost on the 90%+ of symbols that
        will be discarded before Top-N ranking.
    """
    df = _download(symbol)
    if df is None:
        return None

    # Stabilise intraday: score on the last COMPLETED daily bar.
    df = drop_forming_bar(df)

    df = scoring.compute_features(df, benchmark_close=benchmark_close())
    df = df.dropna(subset=["EMA20", "EMA50", "RSI", "ADX", "ATR", "VOL_AVG20"])
    if df.empty:
        return None

    last = df.iloc[-1]

    # Quality / liquidity gate -- skip junk before scoring.
    ok, _why = scoring.passes_quality(last)
    if not ok:
        return None

    # Tag the sector-RS flag on the row BEFORE scoring so the bonus is
    # applied by score_row (keeps the scoring rules the single source of truth).
    if sector and top_sectors and sector in top_sectors:
        last = last.copy()
        last["SECTOR_TOP"] = True

    technical_score, reasons = scoring.score_row(last)

    # ---- ML meta-labeler (opt-in) ----
    # The classifier only sees setups whose rule score already justifies a
    # look, and decides whether to actually take it. Fails open (no filter)
    # if the bundle is None or features can't be extracted.
    ml_prob: float | None = None
    if ml_bundle is not None:
        try:
            import meta_labeler as _ml
            try:
                import regime as _reg_for_ml
                vix_ser = drop_forming_bar(_reg_for_ml._vix_close())
                vix_val = float(vix_ser.iloc[-1]) if vix_ser is not None and len(vix_ser) else None
                reg_state = _reg_for_ml.current_regime().state
            except Exception:
                vix_val = None
                reg_state = "NEUTRAL"
            feats = _ml.features_from_row(last, df, len(df) - 1,
                                          vix=vix_val, regime_state=reg_state)
            take, ml_prob = _ml.take_signal(ml_bundle, feats or {})
            if not take:
                return None
            if ml_prob is not None:
                reasons.append(f"ML p(win) = {ml_prob:.2f}")
        except Exception:
            # Never let a meta-model bug kill live scoring; degrade to no filter.
            ml_prob = None

    # ---- Pro filters (opt-in) ----
    reg = None
    if apply_earnings_blackout:
        blocked, why = earnings.in_earnings_blackout(symbol)
        if blocked:
            return None

    if apply_regime:
        try:
            import regime as _regime
            reg = _regime.current_regime()
            if not reg.allow_new_longs:
                return None
            if reg.score_penalty:
                technical_score = max(0, technical_score - reg.score_penalty)
                reasons.append(f"⚠ Regime {reg.state} (-{reg.score_penalty})")
        except Exception:
            reg = None

    # Fundamental quality overlay for live ranking. This is intentionally not
    # used by the historical backtest yet because current/free fundamentals are
    # point-in-time unsafe for past dates. Missing fields score neutrally.
    if skip_fundamentals:
        # Fast path: rank by technical score alone. Fundamental fields left
        # None; call `enrich_fundamentals` on the top-N to hydrate them.
        score = int(technical_score)
        fs = None
    else:
        fs = fundamentals.fetch_fundamentals(symbol)
        ok, _why = fundamentals.passes_fundamental_filter(fs)
        if not ok:
            return None
        score = fundamentals.blend_score(technical_score, fs.score)

    price = float(last["Close"])

    atr = float(last["ATR"])
    stop_loss = round(price - STOP_LOSS_ATR_MULT * atr, 2)
    target = round(price + TARGET_ATR_MULT * atr, 2)
    risk = price - stop_loss
    reward = target - price
    rr = round(reward / risk, 2) if risk > 0 else 0.0

    # Minimum-R:R gate. Setups that don't offer at least MIN_RISK_REWARD reward
    # per unit of risk are dropped -- taking them mechanically bleeds edge over
    # time regardless of how strong the technical score looks. This is a HARD
    # filter (was previously only displayed, not enforced).
    min_rr = float(getattr(config, "MIN_RISK_REWARD", 0.0))
    if min_rr > 0 and rr < min_rr:
        return None

    qty = _position_qty(price, stop_loss)
    if reg is not None and reg.size_mult < 1.0:
        qty = int(qty * reg.size_mult)

    ret_63_val = last.get("RET_63")
    ret_63 = float(ret_63_val) if pd.notna(ret_63_val) else None

    return StockScore(
        symbol=symbol,
        score=score,
        price=round(price, 2),
        stop_loss=stop_loss,
        target=target,
        risk_reward=rr,
        confidence=_confidence(score),
        qty=qty,
        technical_score=technical_score,
        fundamental_score=(fs.score if fs is not None else None),
        market_cap_cr=(fs.market_cap_cr if fs is not None else None),
        trailing_pe=(fs.trailing_pe if fs is not None else None),
        roe_pct=(fs.roe_pct if fs is not None else None),
        debt_to_equity=(fs.debt_to_equity if fs is not None else None),
        ret_63=ret_63,
        sector=sector,
        ml_prob=ml_prob,
        reasons=reasons,
        fundamental_reasons=(fs.reasons if fs is not None else []),
    )


def analyze_bearish(symbol: str, *, skip_fundamentals: bool = True, **_: object) -> StockScore | None:
    """
    Score a single symbol for a bearish/short swing-trade setup.

    Returns None if data is insufficient or the stock fails the same liquidity /
    volatility quality gate used for long candidates. Fundamentals are not
    blended into bearish ranking because high-quality fundamentals can be a
    headwind for shorts; this is intentionally a technical short-side score.
    """
    df = _download(symbol)
    if df is None:
        return None

    df = drop_forming_bar(df)
    df = scoring.compute_features(df, benchmark_close=benchmark_close())
    df = df.dropna(subset=["EMA20", "EMA50", "RSI", "ADX", "ATR", "VOL_AVG20"])
    if df.empty:
        return None

    last = df.iloc[-1]

    ok, _why = scoring.passes_quality(last)
    if not ok:
        return None

    technical_score, reasons = scoring.score_row_bearish(last)
    score = int(technical_score)

    price = float(last["Close"])
    atr = float(last["ATR"])

    # Short setup: stop is above entry; target is below entry.
    stop_loss = round(price + STOP_LOSS_ATR_MULT * atr, 2)
    target = round(max(0.0, price - TARGET_ATR_MULT * atr), 2)
    risk = stop_loss - price
    reward = price - target
    rr = round(reward / risk, 2) if risk > 0 else 0.0

    min_rr = float(getattr(config, "MIN_RISK_REWARD", 0.0))
    if min_rr > 0 and rr < min_rr:
        return None

    ret_63_val = last.get("RET_63")
    ret_63 = float(ret_63_val) if pd.notna(ret_63_val) else None

    out = StockScore(
        symbol=symbol,
        score=score,
        price=round(price, 2),
        stop_loss=stop_loss,
        target=target,
        risk_reward=rr,
        confidence=_confidence(score),
        qty=_position_qty_short(price, stop_loss),
        technical_score=technical_score,
        fundamental_score=None,
        ret_63=ret_63,
        reasons=["SHORT setup"] + reasons,
    )
    return out


def enrich_fundamentals(scored: list[StockScore]) -> int:
    """
    Hydrate fundamental fields on the ranked-top StockScore objects and
    re-blend the score. Returns the count enriched.

    Companion to `analyze(..., skip_fundamentals=True)`: skip the expensive
    yfinance/Screener fetches on every symbol during a scan (many of which
    are discarded before Top-N), then call this on only the picks that made
    the cut. Idempotent -- rows that already have a fundamental_score are
    skipped.
    """
    if not scored:
        return 0
    n = 0
    for s in scored:
        if s.fundamental_score is not None:
            continue  # already enriched
        try:
            fs = fundamentals.fetch_fundamentals(s.symbol)
        except Exception:
            continue
        # If the hard fundamental filter would have dropped this pick, mark
        # it visibly but keep it in the list so the operator can see WHY
        # (rather than a silent disappearance).
        ok, why = fundamentals.passes_fundamental_filter(fs)
        s.fundamental_score = fs.score
        s.market_cap_cr = fs.market_cap_cr
        s.trailing_pe = fs.trailing_pe
        s.roe_pct = fs.roe_pct
        s.debt_to_equity = fs.debt_to_equity
        s.fundamental_reasons = list(fs.reasons)
        # Re-blend into the ranking score.
        new_score = fundamentals.blend_score(s.technical_score, fs.score)
        s.score = int(new_score)
        s.confidence = _confidence(s.score)
        if not ok:
            s.reasons.append(f"\u26A0 Fundamental filter: {why}")
        n += 1
    return n


