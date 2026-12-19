"""
Backtest the swing-trade scoring rules over historical data.

For each symbol in a universe (file or NIFTY 100 default):
  - Walk daily through the last LOOKBACK_DAYS bars.
  - On any day where the scoring engine emits score >= MIN_SCORE AND the market
    regime is not RISK_OFF, open a hypothetical long on the NEXT bar's open
    (avoids look-ahead) with slippage applied.
  - SL = entry - 1.5*ATR, initial Target = entry + 3.0*ATR.
  - If ENABLE_TRAILING_EXIT: take 1/2 off at 1.5R (move stop to breakeven),
    then trail the remainder by Chandelier Exit (rolling_high - 3*ATR).
  - Track outcome over MAX_HOLD_DAYS: hit target / stop / time-exit.
  - Deduct round-trip costs (BACKTEST_COST_PCT) and slippage at exit.
  - Aggregate win rate, average R-multiple, expectancy, profit factor, DD.

Usage:
    python backtest.py                     # uses NIFTY100 default
    python backtest.py symbols.txt         # one symbol per line (no .NS)
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yfinance as yf
from rich.console import Console
from rich.table import Table

import config
import regime as regime_mod
import scoring
import swing_scorer
from config import STOP_LOSS_ATR_MULT, TARGET_ATR_MULT

console = Console()

LOOKBACK_DAYS = 365 * 2          # 2 years of history
MAX_HOLD_DAYS = 15               # exit if neither SL nor target hit
MIN_SCORE = 70                   # entry threshold

# A small built-in universe so the backtest works out of the box.
DEFAULT_UNIVERSE = [
    "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR",
    "ITC", "SBIN", "BHARTIARTL", "KOTAKBANK", "LT", "AXISBANK",
    "BAJFINANCE", "ASIANPAINT", "MARUTI", "SUNPHARMA", "TITAN", "WIPRO",
    "ULTRACEMCO", "NESTLEIND", "TATAMOTORS", "HCLTECH", "POWERGRID",
    "NTPC", "ONGC", "M&M", "ADANIENT", "JSWSTEEL", "TATASTEEL",
    "COALINDIA", "BAJAJFINSV", "GRASIM", "TECHM", "DRREDDY", "CIPLA",
]


@dataclass
class Trade:
    symbol: str
    entry_date: pd.Timestamp
    entry_price: float
    stop_loss: float
    target: float
    exit_date: pd.Timestamp
    exit_price: float
    outcome: str          # 'TARGET' | 'STOP' | 'TRAIL' | 'TIME'
    r_multiple: float     # net-of-costs reward as multiples of initial risk
    days_held: int
    partial_hit: bool = False


@dataclass
class BTParams:
    """
    Per-run backtest parameters. Everything the sweep / walk-forward needs to
    vary lives here. When `None`, values fall back to module / config defaults
    so callers get the previous behaviour.
    """
    min_score: int = 70
    max_hold_days: int = 15
    sl_atr_mult: float | None = None       # default = STOP_LOSS_ATR_MULT
    tgt_atr_mult: float | None = None      # default = TARGET_ATR_MULT
    apply_regime: bool | None = None       # default = config.ENABLE_REGIME_FILTER
    # Default TRUE so backtests mirror live behaviour (earnings blackout is on
    # by default in the live scanner). Previously False, which quietly made
    # backtests look better than live because gap risk around earnings was not
    # excluded.
    apply_earnings: bool = True
    # Signal-date window (inclusive). If None -> whole prepared frame.
    date_from: pd.Timestamp | None = None
    date_to: pd.Timestamp | None = None
    # ML meta-labeler bundle. If set, each signal is filtered by
    # P(win) >= bundle['threshold'] before it becomes a trade. Same object
    # produced by meta_labeler.train_model + save_model.
    ml_bundle: dict | None = None


def _prepare(symbol: str, lookback_days: int | None = None) -> pd.DataFrame | None:
    days = int(lookback_days if lookback_days is not None else LOOKBACK_DAYS)
    df = yf.download(
        f"{symbol}.NS",
        period=f"{days}d",
        interval="1d",
        progress=False,
        auto_adjust=False,
    )
    if df is None or df.empty or len(df) < 80:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    # Same feature engineering + relative-strength benchmark as the live scorer.
    df = scoring.compute_features(df, benchmark_close=swing_scorer.benchmark_close())
    return df.dropna(subset=["EMA20", "EMA50", "RSI", "ADX", "ATR", "VOL_AVG20"])


# Per-process cache of prepared feature frames. Downloading + computing
# indicators is by far the slowest part; walk-forward / sensitivity sweeps
# re-use the same symbol many times so caching gives a large speedup.
_PREP_CACHE: dict[tuple[str, int], pd.DataFrame | None] = {}


def prepare_cached(symbol: str, lookback_days: int | None = None) -> pd.DataFrame | None:
    key = (symbol, int(lookback_days if lookback_days is not None else LOOKBACK_DAYS))
    if key in _PREP_CACHE:
        return _PREP_CACHE[key]
    df = _prepare(symbol, lookback_days=key[1])
    _PREP_CACHE[key] = df
    return df


def _simulate_trade(df: pd.DataFrame, idx: int, params: BTParams | None = None) -> Trade | None:
    """
    Simulate a long entered at the NEXT bar's open (idx+1), with slippage and
    a full trailing-exit regime. All R math is against the INITIAL risk so a
    trade's R-multiple is directly comparable across symbols and time.
    """
    if idx + 1 >= len(df):
        return None
    p = params or BTParams()
    max_hold = int(p.max_hold_days)
    sl_mult = float(p.sl_atr_mult if p.sl_atr_mult is not None else STOP_LOSS_ATR_MULT)
    tgt_mult = float(p.tgt_atr_mult if p.tgt_atr_mult is not None else TARGET_ATR_MULT)

    signal_row = df.iloc[idx]
    atr = float(signal_row["ATR"])
    slip = float(getattr(config, "BACKTEST_SLIPPAGE_PCT", 0.001))
    cost = float(getattr(config, "BACKTEST_COST_PCT", 0.0025))

    entry_bar = df.iloc[idx + 1]
    entry_price = float(entry_bar["Open"]) * (1.0 + slip)  # adverse slippage
    stop = entry_price - sl_mult * atr
    target = entry_price + tgt_mult * atr
    initial_risk = entry_price - stop
    if initial_risk <= 0:
        return None

    use_trail = bool(getattr(config, "ENABLE_TRAILING_EXIT", True))
    partial_r = float(getattr(config, "PARTIAL_PROFIT_R", 1.5))
    chand_mult = float(getattr(config, "CHANDELIER_ATR_MULT", 3.0))
    partial_level = entry_price + partial_r * initial_risk

    partial_hit = False
    running_stop = stop
    highest_high = float(entry_bar["High"])
    end = min(idx + 2 + max_hold, len(df))

    def _finish(exit_price: float, exit_idx: int, outcome: str) -> Trade:
        exit_price_slipped = exit_price * (1.0 - slip)
        if partial_hit:
            half_exit_1 = partial_level * (1.0 - slip)
            r1 = (half_exit_1 - entry_price) / initial_risk
            r2 = (exit_price_slipped - entry_price) / initial_risk
            gross_r = 0.5 * r1 + 0.5 * r2
        else:
            gross_r = (exit_price_slipped - entry_price) / initial_risk
        cost_r = (cost * entry_price) / initial_risk
        net_r = gross_r - cost_r
        return Trade(
            symbol="", entry_date=df.index[idx + 1], entry_price=round(entry_price, 2),
            stop_loss=round(stop, 2), target=round(target, 2),
            exit_date=df.index[exit_idx], exit_price=round(exit_price_slipped, 2),
            outcome=outcome, r_multiple=round(net_r, 2),
            days_held=exit_idx - (idx + 1), partial_hit=partial_hit,
        )

    for j in range(idx + 2, end):
        bar = df.iloc[j]
        low = float(bar["Low"])
        high = float(bar["High"])
        open_ = float(bar["Open"])
        highest_high = max(highest_high, high)

        # Gap-through stop: if the day OPENS below our stop, we don't get filled
        # at the stop level -- we get filled at the (worse) open. Previously the
        # backtest exited exactly at running_stop even on a gap-down, which
        # understated real-world loss. Same idea for a gap-up through the target
        # when trailing is disabled.
        if open_ <= running_stop:
            outcome = "STOP" if not partial_hit else "TRAIL"
            return _finish(open_, j, outcome)
        if not use_trail and open_ >= target:
            return _finish(open_, j, "TARGET")

        if low <= running_stop:
            outcome = "STOP" if not partial_hit else "TRAIL"
            return _finish(running_stop, j, outcome)

        if not use_trail and high >= target:
            return _finish(target, j, "TARGET")

        if use_trail:
            if not partial_hit and high >= partial_level:
                partial_hit = True
                running_stop = max(running_stop, entry_price)  # BE
            bar_atr = float(bar["ATR"]) if pd.notna(bar.get("ATR")) else atr
            chand = highest_high - chand_mult * bar_atr
            if chand > running_stop:
                running_stop = chand

    last = df.iloc[end - 1]
    return _finish(float(last["Close"]), end - 1, "TIME")


def backtest_symbol(symbol: str, params: BTParams | None = None) -> list[Trade]:
    """
    Backtest one symbol. If `params` is None the module defaults (MIN_SCORE,
    MAX_HOLD_DAYS, config-derived ATR multiples, config-driven regime) apply --
    so existing callers keep working unchanged.
    """
    p = params or BTParams(
        min_score=MIN_SCORE, max_hold_days=MAX_HOLD_DAYS,
        apply_regime=getattr(config, "ENABLE_REGIME_FILTER", True),
    )
    apply_regime = (getattr(config, "ENABLE_REGIME_FILTER", True)
                    if p.apply_regime is None else bool(p.apply_regime))

    df = prepare_cached(symbol)
    if df is None:
        return []

    from earnings import in_earnings_blackout
    nifty_close = regime_mod._benchmark_close_long() if apply_regime else None
    # VIX is needed for the ML meta-labeler as well, so fetch it whenever
    # regime OR an ML bundle is in play.
    vix_close = (regime_mod._vix_close()
                 if (apply_regime or p.ml_bundle is not None) else None)

    # Lazy-load the meta-labeler helpers only if we actually need them.
    _ml = None
    if p.ml_bundle is not None:
        try:
            import meta_labeler as _ml   # noqa: F401
        except Exception:
            _ml = None

    trades: list[Trade] = []
    i = 0
    while i < len(df) - 2:
        # Signal-date window filter (walk-forward / sensitivity slicing).
        sig_date = df.index[i]
        if p.date_from is not None and sig_date < p.date_from:
            i += 1
            continue
        if p.date_to is not None and sig_date > p.date_to:
            break

        row = df.iloc[i]
        ok, _ = scoring.passes_quality(row)
        if ok:
            score, _reasons = scoring.score_row(row)
            skip = False
            adj_score = score
            reg_state = "NEUTRAL"
            if apply_regime and nifty_close is not None:
                reg = regime_mod.regime_at(sig_date, nifty_close, vix_close)
                reg_state = reg.state
                if not reg.allow_new_longs:
                    skip = True
                else:
                    adj_score = max(0, score - reg.score_penalty)

            # Earnings blackout (opt-in; point-in-time-approximate -- see caller).
            if not skip and p.apply_earnings and (df.index[-1] - sig_date).days <= 90:
                blocked, _why = in_earnings_blackout(symbol, sig_date.to_pydatetime())
                if blocked:
                    skip = True

            # ML meta-labeler gate (opt-in; point-in-time VIX + regime).
            if not skip and _ml is not None and adj_score >= p.min_score:
                vix_val = None
                if vix_close is not None and len(vix_close) > 0:
                    try:
                        vix_val = float(vix_close.loc[:sig_date].iloc[-1])
                    except Exception:
                        vix_val = None
                feats = _ml.features_from_row(row, df, i, vix_val, reg_state)
                take, _prob = _ml.take_signal(p.ml_bundle, feats or {})
                if not take:
                    skip = True

            if not skip and adj_score >= p.min_score:
                t = _simulate_trade(df, i, p)
                if t:
                    t.symbol = symbol
                    trades.append(t)
                    i += t.days_held + 1
                    continue
        i += 1
    return trades


def run_universe(universe: list[str], params: BTParams | None = None,
                 workers: int | None = None) -> list[Trade]:
    """Parallel backtest across a symbol universe. Returns a flat trade list."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    workers = int(workers or config.MAX_WORKERS)
    trades: list[Trade] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(backtest_symbol, s, params) for s in universe]
        for fut in as_completed(futures):
            try:
                trades.extend(fut.result())
            except Exception:
                pass
    return trades


def _load_universe(path: str | None) -> list[str]:
    if not path:
        return DEFAULT_UNIVERSE
    p = Path(path)
    return [line.strip() for line in p.read_text().splitlines() if line.strip()]


def _summary(trades: list[Trade]) -> dict:
    if not trades:
        return {"trades": 0}
    rs = [t.r_multiple for t in trades]
    wins = [t for t in trades if t.r_multiple > 0]
    gross_win = sum(r for r in rs if r > 0)
    gross_loss = abs(sum(r for r in rs if r < 0))
    avg_r = sum(rs) / len(rs)

    # Max drawdown on the cumulative-R equity curve (ordered by exit date).
    ordered = sorted(trades, key=lambda t: t.exit_date)
    cum = 0.0
    peak = 0.0
    max_dd = 0.0
    for t in ordered:
        cum += t.r_multiple
        peak = max(peak, cum)
        max_dd = min(max_dd, cum - peak)

    # Sharpe-like consistency: mean R / std R (per-trade, not annualised).
    if len(rs) > 1:
        mean = avg_r
        var = sum((r - mean) ** 2 for r in rs) / (len(rs) - 1)
        std = var ** 0.5
        sharpe = round(mean / std, 2) if std > 0 else 0.0
    else:
        sharpe = 0.0

    return {
        "trades": len(trades),
        "win_rate_%": round(100 * len(wins) / len(trades), 1),
        "avg_R": round(avg_r, 2),
        "total_R": round(sum(rs), 2),
        "expectancy_R": round(avg_r, 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else float("inf"),
        "max_drawdown_R": round(max_dd, 2),
        "sharpe_per_trade": sharpe,
        "best_R": round(max(rs), 2),
        "worst_R": round(min(rs), 2),
        "avg_days_held": round(sum(t.days_held for t in trades) / len(trades), 1),
    }


# Public alias so other modules (walk_forward, app) don't reach into privates.
summarize = _summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("universe", nargs="?", default=None,
                        help="Optional path to a file with one NSE symbol per line")
    args = parser.parse_args()

    universe = _load_universe(args.universe)
    console.rule(f"[bold cyan]Backtest ({len(universe)} symbols, "
                 f"{LOOKBACK_DAYS}d, score>={MIN_SCORE})")

    all_trades: list[Trade] = []
    for sym in universe:
        try:
            tr = backtest_symbol(sym)
            all_trades.extend(tr)
            if tr:
                console.print(f"  {sym}: {len(tr)} trades")
        except Exception as e:
            console.print(f"  [red]{sym}: {e}")

    console.rule("[bold green]Aggregate Results")
    s = _summary(all_trades)
    if s["trades"] == 0:
        console.print("[yellow]No trades triggered. Lower MIN_SCORE or extend universe.[/]")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("Metric")
    table.add_column("Value", justify="right")
    for k, v in s.items():
        table.add_row(k, str(v))
    console.print(table)

    # Outcome breakdown
    outcomes = {"TARGET": 0, "STOP": 0, "TRAIL": 0, "TIME": 0}
    for t in all_trades:
        outcomes[t.outcome] = outcomes.get(t.outcome, 0) + 1
    console.print("\n[bold]Outcome breakdown:[/]")
    for k, v in outcomes.items():
        console.print(f"  {k:<7} {v}")


if __name__ == "__main__":
    main()

