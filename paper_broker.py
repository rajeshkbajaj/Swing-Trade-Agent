"""
Paper-trading harness for the swing-trade agent.

Purpose
-------
Backtests are cheap and clean; real trading is messy. This module runs the
agent end-to-end on LIVE prices in a simulated portfolio -- no broker, no
money, no execution risk -- so you can catch problems that a historical
backtest can never see:

  * Symbols that Yahoo has renamed / delisted since the scan.
  * Weekend + holiday close/open jumps you didn't model.
  * ATR that widens overnight, blowing through your stop on the open.
  * Corporate actions (splits, bonuses) that change the price scale.
  * Your own operational habits (did you actually check exits every day?).

The mental model matches the backtest exactly:
  - Enter at NEXT BAR's open (with slippage).
  - Exit on stop, trailing stop (chandelier), 1.5R partial, or time-out.
  - Costs and slippage from `config.BACKTEST_*_PCT` are applied so paper R
    numbers are directly comparable to backtest R numbers.

State is persisted to `.cache/paper_portfolio.json` -- safe across restarts.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from datetime import date
from pathlib import Path

import pandas as pd
import yfinance as yf

import config
import json_store

_STATE_FILE = Path(__file__).parent / config.CACHE_DIR / "paper_portfolio.json"
_STATE_FILE.parent.mkdir(exist_ok=True, parents=True)


# ---------------------------------------------------------------- data model
@dataclass
class Position:
    symbol: str
    entry_date: str          # ISO date string
    entry_price: float
    qty: int
    stop_loss: float
    target: float
    initial_risk: float      # entry_price - stop_loss (per share)
    running_stop: float      # trails up over time
    highest_high: float      # rolling max High since entry (for chandelier)
    partial_hit: bool = False
    days_open: int = 0
    source: str = "unknown"  # "rules_only" | "rules_ml" | "llm_ranked" | manual
    score: int = 0
    ml_prob: float | None = None
    llm_score: float | None = None
    verdict: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ClosedTrade:
    symbol: str
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    qty: int
    stop_loss: float
    target: float
    outcome: str          # "TARGET" | "STOP" | "TRAIL" | "TIME" | "MANUAL"
    r_multiple: float
    days_held: int
    pnl_rupees: float
    partial_hit: bool
    source: str = "unknown"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Portfolio:
    starting_capital: float
    cash: float
    created_at: str
    positions: list[Position] = field(default_factory=list)
    closed: list[ClosedTrade] = field(default_factory=list)
    # Daily equity marks: {"YYYY-MM-DD": equity_value}
    equity_curve: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "starting_capital": self.starting_capital,
            "cash": self.cash,
            "created_at": self.created_at,
            "positions": [p.to_dict() for p in self.positions],
            "closed": [c.to_dict() for c in self.closed],
            "equity_curve": self.equity_curve,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Portfolio":
        pos = [Position(**p) for p in d.get("positions", [])]
        closed = [ClosedTrade(**c) for c in d.get("closed", [])]
        return cls(
            starting_capital=float(d.get("starting_capital", 100000.0)),
            cash=float(d.get("cash", d.get("starting_capital", 100000.0))),
            created_at=d.get("created_at", date.today().isoformat()),
            positions=pos, closed=closed,
            equity_curve=dict(d.get("equity_curve", {})),
        )


# ---------------------------------------------------------------- persistence
def load_portfolio(default_capital: float | None = None) -> Portfolio:
    """Load state from disk; create a fresh portfolio if none exists."""
    if _STATE_FILE.exists():
        try:
            return Portfolio.from_dict(json.loads(_STATE_FILE.read_text()))
        except Exception:
            pass
    cap = float(default_capital if default_capital is not None
                else getattr(config, "ACCOUNT_SIZE", 100000.0))
    return Portfolio(starting_capital=cap, cash=cap,
                     created_at=date.today().isoformat())


def save_portfolio(p: Portfolio) -> None:
    json_store.write_json(_STATE_FILE, p.to_dict(), indent=2, default=str)


def reset_portfolio(starting_capital: float | None = None) -> Portfolio:
    """Wipe state and start over."""
    p = Portfolio(
        starting_capital=float(starting_capital
                               if starting_capital is not None
                               else getattr(config, "ACCOUNT_SIZE", 100000.0)),
        cash=float(starting_capital
                   if starting_capital is not None
                   else getattr(config, "ACCOUNT_SIZE", 100000.0)),
        created_at=date.today().isoformat(),
    )
    save_portfolio(p)
    return p


# ---------------------------------------------------------------- market data
def _latest_bars(symbols: list[str], days: int = 5) -> dict[str, pd.DataFrame]:
    """
    Batch-fetch the last `days` daily bars for each symbol. Returns
    {symbol: DataFrame(Open, High, Low, Close, Volume)} keyed by cleaned symbol.
    """
    if not symbols:
        return {}
    tickers = [f"{s}.NS" for s in symbols]
    try:
        data = yf.download(
            tickers, period=f"{days + 3}d", interval="1d",
            progress=False, auto_adjust=False, group_by="ticker",
            threads=True,
        )
    except Exception:
        return {}
    out: dict[str, pd.DataFrame] = {}
    if data is None or data.empty:
        return out
    for sym, tkr in zip(symbols, tickers):
        try:
            if isinstance(data.columns, pd.MultiIndex):
                if tkr not in data.columns.get_level_values(0):
                    continue
                sub = data[tkr].dropna(how="all")
            else:
                sub = data.dropna(how="all")
            if sub is not None and not sub.empty:
                out[sym] = sub.tail(days)
        except Exception:
            continue
    return out


def _last_close(bars: pd.DataFrame | None) -> float | None:
    if bars is None or bars.empty or "Close" not in bars:
        return None
    v = bars["Close"].dropna()
    return float(v.iloc[-1]) if len(v) else None


# ---------------------------------------------------------------- ingesting picks
def _round_qty(cash: float, price: float, sl: float,
               risk_pct: float | None = None) -> int:
    """Position size to risk `risk_pct` (of cash) on the entry -> stop distance."""
    if price <= 0 or sl >= price:
        return 0
    risk_per_share = price - sl
    risk_pct = float(risk_pct if risk_pct is not None
                     else getattr(config, "RISK_PER_TRADE_PCT", 1.0))
    risk_amount = cash * (risk_pct / 100.0)
    q = int(risk_amount // risk_per_share)
    # Cap notional to 15% of cash so one huge-ATR% name can't dominate.
    max_notional = 0.15 * cash
    q = min(q, int(max_notional // price))
    return max(0, q)


def open_positions_from_picks(picks: list[dict],
                               p: Portfolio | None = None,
                               source: str = "rules_ml") -> tuple[Portfolio, list[str], list[str]]:
    """
    Open a paper position for each pick dict in `picks`.

    Each pick dict must have: symbol, price, stop_loss, target.
    Optional: score, ml_prob, llm_score, verdict, qty (if you want to
    override the risk-based sizing).

    Returns (portfolio, opened_symbols, skipped_symbols).
    Skips duplicates (symbol already open), zero-qty (blown risk budget),
    or if entry cost exceeds cash on hand.
    """
    p = p or load_portfolio()
    opened: list[str] = []
    skipped: list[str] = []
    open_syms = {pos.symbol for pos in p.positions}

    # Slippage on entry -- realistic 0.1% adverse.
    slip = float(getattr(config, "BACKTEST_SLIPPAGE_PCT", 0.001))

    for pk in picks:
        sym = str(pk.get("symbol", "")).upper()
        if not sym or sym in open_syms:
            skipped.append(sym or "?")
            continue
        try:
            close = float(pk["price"])
            sl = float(pk["stop_loss"])
            tgt = float(pk["target"])
        except (KeyError, TypeError, ValueError):
            skipped.append(sym)
            continue
        entry = close * (1.0 + slip)
        risk = entry - sl
        if risk <= 0:
            skipped.append(sym)
            continue
        qty = int(pk.get("qty") or _round_qty(p.cash, entry, sl))
        if qty <= 0:
            skipped.append(sym)
            continue
        notional = qty * entry
        if notional > p.cash:
            # Shrink to what we can afford.
            qty = int(p.cash // entry)
            notional = qty * entry
            if qty <= 0:
                skipped.append(sym)
                continue

        p.positions.append(Position(
            symbol=sym,
            entry_date=date.today().isoformat(),
            entry_price=round(entry, 2),
            qty=qty,
            stop_loss=round(sl, 2),
            target=round(tgt, 2),
            initial_risk=round(risk, 4),
            running_stop=round(sl, 2),
            highest_high=round(entry, 2),
            source=source,
            score=int(pk.get("score", 0) or 0),
            ml_prob=(float(pk["ml_prob"])
                     if pk.get("ml_prob") is not None else None),
            llm_score=(float(pk["llm_score"])
                       if pk.get("llm_score") is not None else None),
            verdict=pk.get("verdict"),
        ))
        p.cash -= notional
        opened.append(sym)
        open_syms.add(sym)

    save_portfolio(p)
    return p, opened, skipped


# ---------------------------------------------------------------- mark-to-market + exits
def mark_and_manage(p: Portfolio | None = None,
                    apply_trailing: bool | None = None,
                    live_prices: dict[str, float] | None = None) -> tuple[Portfolio, list[ClosedTrade]]:
    """
    Fetch latest bars, walk each open position:
      * Update days_open, highest_high, running_stop (chandelier).
      * Check stop (Low <= running_stop) -> close.
      * Check partial 1.5R -> mark partial_hit, move stop to breakeven.
      * Check target OR MAX_HOLD_DAYS timeout.
      * Record daily equity mark.

    `live_prices` (optional): {SYMBOL: ltp} from a real broker (e.g. Upstox).
    When supplied, the daily equity mark uses these fresher intraday prices
    instead of Yahoo's last close. Exit detection still uses the daily OHLC
    bars because they capture the full High/Low range of the session.

    Returns (portfolio, list_of_newly_closed_trades).
    """
    p = p or load_portfolio()
    if not p.positions:
        _record_equity(p, cash_only=True)
        save_portfolio(p)
        return p, []

    trailing = bool(apply_trailing if apply_trailing is not None
                    else getattr(config, "ENABLE_TRAILING_EXIT", True))
    partial_r = float(getattr(config, "PARTIAL_PROFIT_R", 1.5))
    chand_mult = float(getattr(config, "CHANDELIER_ATR_MULT", 3.0))
    max_hold = 15  # matches backtest MAX_HOLD_DAYS default
    slip = float(getattr(config, "BACKTEST_SLIPPAGE_PCT", 0.001))
    cost = float(getattr(config, "BACKTEST_COST_PCT", 0.0025))

    symbols = [pos.symbol for pos in p.positions]
    bars_by_sym = _latest_bars(symbols, days=10)

    still_open: list[Position] = []
    newly_closed: list[ClosedTrade] = []
    today = date.today()

    for pos in p.positions:
        bars = bars_by_sym.get(pos.symbol)
        if bars is None or bars.empty:
            # Data missing -- leave as-is, don't invent numbers.
            still_open.append(pos)
            continue

        # ATR estimate from the latest window (used for chandelier trail).
        atr = _estimate_atr(bars)

        # Update days_open based on calendar days since entry (approx).
        try:
            entry_d = date.fromisoformat(pos.entry_date)
            pos.days_open = max(0, (today - entry_d).days)
        except Exception:
            pass

        last_bar = bars.iloc[-1]
        last_close = float(last_bar["Close"])
        bar_high = float(last_bar["High"])
        bar_low = float(last_bar["Low"])
        pos.highest_high = max(pos.highest_high, bar_high)

        entry_price = pos.entry_price
        initial_risk = pos.initial_risk
        partial_level = entry_price + partial_r * initial_risk

        exit_price: float | None = None
        outcome: str = ""

        # Stop check FIRST (conservative).
        if bar_low <= pos.running_stop:
            exit_price = pos.running_stop * (1.0 - slip)
            outcome = "TRAIL" if pos.partial_hit else "STOP"
        elif not trailing and bar_high >= pos.target:
            exit_price = pos.target * (1.0 - slip)
            outcome = "TARGET"
        else:
            # Advance the running state.
            if trailing:
                if not pos.partial_hit and bar_high >= partial_level:
                    pos.partial_hit = True
                    pos.running_stop = max(pos.running_stop, entry_price)  # BE
                if atr and atr > 0:
                    chand = pos.highest_high - chand_mult * atr
                    if chand > pos.running_stop:
                        pos.running_stop = round(chand, 2)

            # Time-out?
            if pos.days_open >= max_hold:
                exit_price = last_close * (1.0 - slip)
                outcome = "TIME"

        if exit_price is None:
            still_open.append(pos)
            continue

        # Realise the trade.
        gross_r_per_share = exit_price - entry_price
        r_multiple = round(gross_r_per_share / initial_risk, 3)
        cost_r = (cost * entry_price) / initial_risk
        r_multiple_net = round(r_multiple - cost_r, 3)

        # If partial was hit, half was booked at partial_level, half at exit.
        if pos.partial_hit:
            half1 = (partial_level * (1.0 - slip) - entry_price) / initial_risk
            half2 = (exit_price - entry_price) / initial_risk
            r_multiple_net = round(0.5 * half1 + 0.5 * half2 - cost_r, 3)

        exit_proceeds = pos.qty * exit_price
        cost_rupees = cost * pos.qty * entry_price
        pnl = exit_proceeds - pos.qty * entry_price - cost_rupees
        p.cash += exit_proceeds - cost_rupees

        trade = ClosedTrade(
            symbol=pos.symbol,
            entry_date=pos.entry_date,
            exit_date=today.isoformat(),
            entry_price=round(entry_price, 2),
            exit_price=round(exit_price, 2),
            qty=pos.qty,
            stop_loss=pos.stop_loss,
            target=pos.target,
            outcome=outcome,
            r_multiple=r_multiple_net,
            days_held=pos.days_open,
            pnl_rupees=round(pnl, 2),
            partial_hit=pos.partial_hit,
            source=pos.source,
        )
        newly_closed.append(trade)
        p.closed.append(trade)

    p.positions = still_open
    _record_equity(p, bars_by_sym=bars_by_sym, live_prices=live_prices)
    save_portfolio(p)
    return p, newly_closed


def _estimate_atr(bars: pd.DataFrame) -> float | None:
    """Rough ATR from up to 10 recent bars."""
    if bars is None or len(bars) < 2:
        return None
    tr = pd.concat([
        (bars["High"] - bars["Low"]),
        (bars["High"] - bars["Close"].shift()).abs(),
        (bars["Low"] - bars["Close"].shift()).abs(),
    ], axis=1).max(axis=1)
    if tr.dropna().empty:
        return None
    return float(tr.dropna().tail(10).mean())


def _record_equity(p: Portfolio,
                    bars_by_sym: dict[str, pd.DataFrame] | None = None,
                    cash_only: bool = False,
                    live_prices: dict[str, float] | None = None) -> None:
    """Compute today's equity mark from cash + MTM unrealized."""
    equity = p.cash
    if not cash_only:
        bars_by_sym = bars_by_sym or {}
        live_prices = live_prices or {}
        for pos in p.positions:
            # Prefer a live broker LTP when available, else Yahoo last close,
            # else the entry price (so a data gap doesn't distort equity).
            price = live_prices.get(pos.symbol)
            if price is None:
                price = _last_close(bars_by_sym.get(pos.symbol))
            if price is None:
                price = pos.entry_price
            equity += price * pos.qty
    p.equity_curve[date.today().isoformat()] = round(float(equity), 2)


# ---------------------------------------------------------------- reporting
def summary(p: Portfolio) -> dict:
    equity = p.cash
    mtm_value = 0.0
    # Use last known equity curve for MTM if we don't want to hit the network here.
    for pos in p.positions:
        mtm_value += pos.qty * pos.entry_price
    equity_now = None
    if p.equity_curve:
        last_key = sorted(p.equity_curve.keys())[-1]
        equity_now = p.equity_curve[last_key]

    realised_r = sum(c.r_multiple for c in p.closed)
    realised_pnl = sum(c.pnl_rupees for c in p.closed)
    n = len(p.closed)
    wins = [c for c in p.closed if c.r_multiple > 0]
    equity_series = pd.Series(p.equity_curve).sort_index()
    max_dd_abs = 0.0
    if len(equity_series) > 1:
        peak = equity_series.cummax()
        dd = equity_series - peak
        max_dd_abs = float(dd.min())

    return {
        "starting_capital": p.starting_capital,
        "cash": round(p.cash, 2),
        "positions": len(p.positions),
        "equity_now": equity_now if equity_now is not None else round(equity, 2),
        "realised_pnl": round(realised_pnl, 2),
        "realised_R": round(realised_r, 2),
        "trades_closed": n,
        "win_rate_%": round(100 * len(wins) / n, 1) if n else 0.0,
        "avg_R": round(realised_r / n, 2) if n else 0.0,
        "max_dd_rupees": round(max_dd_abs, 2),
        "return_%": round(100 * (
            ((equity_now or equity) - p.starting_capital) / p.starting_capital
        ), 2),
    }

