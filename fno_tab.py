"""Streamlit F&O tab: Telegram option calls -> call study -> similar-setup scan."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).parent
OUT = ROOT / "output"
CALLS_CSV = OUT / "telegram_calls.csv"
REPORT_MD = OUT / "call_study_report.md"
SCAN_CSV = OUT / "call_like_scan.csv"
PROFILE_JSON = OUT / "call_profile.json"
STRAT_MD = OUT / "swing_strategy_report.md"
BT_MD = OUT / "strategy_backtest_report.md"


def _run(args: list[str]) -> tuple[int, str]:
    p = subprocess.run(
        [sys.executable, *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=1800,
    )
    return p.returncode, (p.stdout + "\n" + p.stderr).strip()


def _parse_quick_score_output(log: str) -> dict[str, list[dict[str, str | int]]]:
    sections: dict[str, list[dict[str, str | int]]] = {"CE": [], "PE": []}
    current: str | None = None

    for raw in log.splitlines():
        line = raw.strip()
        if not line:
            continue

        upper = line.upper()
        if upper.startswith("TOP 5 CE CALLS"):
            current = "CE"
            continue
        if upper.startswith("TOP 5 PE CALLS"):
            current = "PE"
            continue
        if current is None:
            continue

        match = re.match(
            r"^([A-Z0-9&]+)\s+(\d{1,3})/100\s+(HIGH|MEDIUM|LOW)\s*$",
            line,
            re.IGNORECASE,
        )
        if match:
            sections[current].append(
                {
                    "symbol": match.group(1).upper(),
                    "score": int(match.group(2)),
                    "confidence": match.group(3).upper(),
                }
            )

    return sections


# --------------------------------------------------------------- sections ----

def _render_calls() -> bool:
    """Section 1. Returns False if there is no calls file yet."""
    st.markdown("### 1) Channel calls")
    c1, c2, _ = st.columns([1, 1, 2])
    days = c1.number_input("History (days)", 7, 365, 120, key="fno_days")

    if c2.button("\U0001F504 Fetch from Telegram", key="fno_fetch",
                 use_container_width=True):
        if not (ROOT / "tg.session").exists():
            st.error(
                "No Telegram session yet. Run `python telegram_calls.py` once in a "
                "terminal to log in, then retry."
            )
        else:
            with st.spinner("Fetching messages\u2026"):
                rc, log = _run(["telegram_calls.py", "--days", str(int(days))])
            (st.success if rc == 0 else st.error)(log[-400:] or "done")

    if not CALLS_CSV.exists():
        st.info("No calls file yet \u2014 click **Fetch from Telegram**.")
        return False

    calls = pd.read_csv(CALLS_CSV)
    if "direction" not in calls.columns:
        st.warning("Calls file is from an older version \u2014 fetch again to add direction.")
    calls["direction"] = calls.get("direction", "").fillna("")

    f1, f2 = st.columns(2)
    dsel = f1.multiselect("View", ["BULL", "BEAR"], default=["BULL", "BEAR"], key="fno_dir")
    latest_only = f2.checkbox("Latest day only", value=True, key="fno_latest")

    view = calls[calls.direction.isin(dsel) | (calls.direction == "")] if dsel else calls
    if latest_only and not view.empty:
        view = view[view.date == view.date.max()]

    cols = [c for c in ("date", "symbol", "direction", "opt", "strike", "text")
            if c in view.columns]
    st.dataframe(
        view.sort_values("date", ascending=False)[cols],
        use_container_width=True,
        hide_index=True,
        height=260,
    )
    st.caption(f"{len(calls)} calls total, {calls.symbol.nunique()} symbols.")
    return True


def _render_study() -> None:
    """Section 2."""
    st.markdown("### 2) What's behind the calls (technical study)")
    if st.button("\U0001F52C Run study", key="fno_study"):
        with st.spinner("Downloading prices and computing indicators\u2026"):
            rc, log = _run(["call_analysis.py", "study"])
        if rc != 0:
            st.error(log[-800:])

    if STRAT_MD.exists():
        with st.expander("Strategy report", expanded=False):
            st.markdown(STRAT_MD.read_text(encoding="utf-8"))

    st.error(
        "**Validation result \u2014 read before trading any of this.**\n\n"
        "After removing look-ahead bias (calls are posted *during* the session, so entry is "
        "the NEXT bar's open), the channel's bullish calls show **median -0.21% over 20 days, "
        "49% win rate**, and a 2xATR target is hit before a 1xATR stop only **30%** of the time. "
        "A permutation test (`research/selection_skill.py`) puts their stock-selection edge at "
        "**p = 0.06 \u2014 not significant**. Backtesting the learned rules across the whole F&O "
        "universe (`research/strategy_backtest.py`) lost money at *every* stop/target combination tested, "
        "and signal bars underperformed random entries.\n\n"
        "Use the scan below as a **watchlist of channel-like setups** to feed into your own "
        "scoring \u2014 not as entry signals."
    )
    st.caption(
        "Follow-up (`research/channel_profile.py`): the +0.35% average excess over the F&O universe is "
        "**not significant (t = 1.35)** and comes entirely from 3 names (MCX, HFCL, LAURUSLABS) "
        "\u2014 excluding them it is -0.14%. It is also +0.87% in the first half of the sample "
        "and -0.18% in the second. Sector tilt explains none of it (excess vs same-sector peers "
        "+0.42%, essentially the same as vs the market)."
    )

    if BT_MD.exists():
        with st.expander("Universe backtest report", expanded=False):
            st.markdown(BT_MD.read_text(encoding="utf-8"))
    else:
        st.info("Run the study to build the BULL / BEAR profiles.")


_REFRESH_SECS = {"30s": 30, "60s": 60, "5m": 300}


def _show_scan_results() -> None:
    res = st.session_state.get("fno_scan_res")
    if res is None and SCAN_CSV.exists():
        res = pd.read_csv(SCAN_CSV)
    if res is not None and len(res):
        st.dataframe(res, use_container_width=True, hide_index=True)
    elif res is not None:
        st.info("No matches today.")


def _render_scan() -> None:
    """Section 3. The scan runs only on button press or when auto-refresh is on."""
    st.markdown("### 3) Find similar setups in the F&O universe")
    s1, s2, s3 = st.columns([1.3, 1.1, 1.8])
    which = s1.selectbox("View", ["Both", "BULL", "BEAR"], key="fno_scan_dir")
    top = s2.number_input("Top N per view", 5, 100, 25, key="fno_top")
    refresh_every = s3.selectbox(
        "Refresh",
        ["Off", "30s", "60s", "5m"],
        index=0,
        key="fno_scan_refresh",
        help="Re-run the scan automatically while this section is open. "
             "Off by default so the dashboard does not scan on every load.",
    )

    def _run_scan(progress=None) -> pd.DataFrame:
        import call_analysis as ca
        from fno_list import FNO_SYMBOLS

        kwargs = {"progress": progress} if progress is not None else {}
        return ca.scan(
            sorted(FNO_SYMBOLS),
            int(top),
            None if which == "Both" else which,
            **kwargs,
        )

    if st.button("\U0001F50E Scan F&O", key="fno_scan",
                 disabled=not PROFILE_JSON.exists()):
        bar = st.progress(0.0, text="Scanning…")
        st.session_state["fno_scan_res"] = _run_scan(
            progress=lambda i, n: bar.progress(i / n, text=f"Scanning {i}/{n}"),
        )
        bar.empty()

    interval = _REFRESH_SECS.get(refresh_every)
    if interval and PROFILE_JSON.exists():
        # Fragment re-runs only this section on a timer (no full-page reload).
        @st.fragment(run_every=interval)
        def _auto_refresh() -> None:
            st.session_state["fno_scan_res"] = _run_scan()
            _show_scan_results()

        _auto_refresh()
    else:
        _show_scan_results()


def _render_quick_score() -> None:
    """Section 4. Independent of the Telegram calls file."""
    st.markdown("### 4) Top 5 CE / PE calls")
    if st.button("\U0001F4CA Run quick-score board", key="fno_quick_score",
                 use_container_width=True):
        with st.spinner("Scoring the watchlist\u2026"):
            rc, log = _run(["quick_score.py"])
        st.session_state["fno_quick_res"] = (rc, log)

    # Keep the last result on screen so other widgets don't wipe it out.
    saved = st.session_state.get("fno_quick_res")
    if saved is None:
        st.caption("Click the button to score the watchlist (takes a few seconds).")
        return
    rc, log = saved

    if rc != 0:
        st.error(log[-1200:] or "Quick score failed.")
        return

    parsed = _parse_quick_score_output(log)
    ce_rows, pe_rows = parsed["CE"], parsed["PE"]

    if ce_rows:
        ce_df = pd.DataFrame(ce_rows).sort_values(["score", "symbol"],
                                                  ascending=[False, True])
        st.subheader("CE calls")
        st.dataframe(ce_df[["symbol", "score", "confidence"]],
                     use_container_width=True, hide_index=True)
    else:
        st.info("No CE candidates cleared the minimum score.")

    if pe_rows:
        pe_df = pd.DataFrame(pe_rows).sort_values(["score", "symbol"],
                                                  ascending=[False, True])
        st.subheader("PE calls")
        st.dataframe(pe_df[["symbol", "score", "confidence"]],
                     use_container_width=True, hide_index=True)
    else:
        st.info("No PE candidates cleared the minimum score.")

    with st.expander("Raw output", expanded=False):
        st.code(log, language="text")


SWING_COLUMNS = ["Symbol", "Chart", "Status", "Expected R", "Latest quote", "Live check", "RS 3M %",
                 "Setup", "Signal date", "Entry", "Stop", "Target 2R", "Target 3R", "Quantity",
                 "Past signals", "2R hit rate %", "Reasons"]


def _scan_bull_symbols() -> dict[str, float]:
    """BULL rows from section 3 (latest scan, else the saved CSV), mapped to their last price."""
    res = st.session_state.get("fno_scan_res")
    if res is None and SCAN_CSV.exists():
        res = pd.read_csv(SCAN_CSV)
    if res is None or res.empty or not {"symbol", "direction"} <= set(res.columns):
        return {}
    bull = res[res["direction"] == "BULL"].drop_duplicates("symbol")
    prices = bull["close"] if "close" in bull.columns else pd.Series(float("nan"), index=bull.index)
    return dict(zip(bull["symbol"].astype(str), prices))


def _render_swing_picks() -> None:
    """Section 5. Applies a chosen swing rule set to section 3's bullish setups for a chosen hold."""
    from nse_tab import RULES_PASS, _chart_column, _market_panel, _with_tradingview_links
    from nse_workflow import DEFAULT_MIN_TURNOVER_CR, MAX_STRETCH_ATR, NSEClient, NSEError, run_symbol_scan

    import math

    from nse_workflow import MAX_HOLDING_DAYS
    from swing_picks_ui import render_rule_picks, rule_and_hold_selectors

    st.markdown("### 5) Swing picks from section 3 (hold 20 days to 3 months)")
    symbols = _scan_bull_symbols()
    if not symbols:
        st.info("No BULL stocks from section 3 yet. Run **Scan F&O** in section 3 first.")
        return
    st.caption(f"{len(symbols)} BULL stocks from section 3: {', '.join(list(symbols)[:30])}"
               f"{'…' if len(symbols) > 30 else ''}. BEAR (PE) setups are skipped: they are not long swing trades.")
    choice, hold, hold_label = rule_and_hold_selectors("fno", (NSE_RULES,))
    if choice != NSE_RULES:
        render_rule_picks(list(symbols), choice, hold, hold_label, key="fno")
        return
    # NSE rules count calendar days and support at most MAX_HOLDING_DAYS.
    nse_days = min(MAX_HOLDING_DAYS, math.ceil(hold * 7 / 5))
    if nse_days < math.ceil(hold * 7 / 5):
        st.info(f"NSE tab rules support holds up to {MAX_HOLDING_DAYS} days, so this check uses "
                f"{MAX_HOLDING_DAYS} days. For 2-3 month holds pick another rule set (e.g. Weinstein Stage 2 "
                "or Minervini), which are built for longer trends.")
    st.caption(
        "Checks each stock with official NSE data: NIFTY 50 "
        "uptrend, stronger than NIFTY over 3/6 months, price above rising EMAs and a rising weekly trend, "
        "a recent breakout or EMA20 pullback, not over-extended, liquid, and no surveillance flag or "
        f"board meeting / ex-date in the next {nse_days} days. Stops use at least 2x ATR so normal "
        "swings during the hold don't stop you out."
    )

    with st.form("fno_swing_form"):
        c1, c2, c3 = st.columns(3)
        account = c1.number_input("Account equity (INR; 0 skips sizing)", min_value=0.0, value=0.0,
                                  step=1000.0, key="fno_swing_account")
        cash = c2.number_input("Available cash (INR)", min_value=0.0, value=0.0, step=1000.0,
                               key="fno_swing_cash")
        risk = c3.slider("Maximum account risk per trade (%)", 1.0, 2.0, 1.0, 0.1, key="fno_swing_risk")
        c1, c2, c3 = st.columns(3)
        turnover = c1.number_input("Minimum avg daily traded value (₹ crore)", 0.0, 1000.0,
                                   DEFAULT_MIN_TURNOVER_CR, 1.0, key="fno_swing_turnover")
        stretch = c2.slider("Max stretch above EMA20 (ATR)", 1.5, 5.0, MAX_STRETCH_ATR, 0.5,
                            key="fno_swing_stretch")
        mode = c3.selectbox("Data transport", ["Auto", "API only", "Playwright"], key="fno_swing_mode")
        submitted = st.form_submit_button("\U0001F3AF Find swing picks", type="primary")

    if submitted:
        st.session_state.pop("fno_swing_res", None)
        bar = st.progress(0.0, text="Checking NIFTY 50 market trend")

        def progress(done, total, text):
            bar.progress(done / total if total else 0.0, text=text)

        try:
            with NSEClient(mode) as client:
                st.session_state["fno_swing_res"] = run_symbol_scan(
                    client, symbols, holding_days=nse_days, account=account, cash=cash,
                    risk_pct=risk, min_turnover_cr=turnover, max_stretch_atr=stretch,
                    source="F&O scan", progress=progress)
                st.session_state["fno_swing_res"]["holding_days"] = nse_days
        except NSEError as exc:
            st.error(f"Swing check could not complete: {exc}")
        finally:
            bar.empty()

    scan = st.session_state.get("fno_swing_res")
    if not scan:
        return
    st.caption(f"Checked {scan['created_ist']} | completed session {scan['expected_eod']} | "
               f"{scan['analyzed_count']} stocks analyzed.")
    for warning in scan["warnings"]:
        st.warning(warning)
    _market_panel(scan)
    table = scan["results"]
    if table.empty:
        return
    picks = table[table["Status"].isin(RULES_PASS)]
    config = {
        "Symbol": st.column_config.TextColumn(pinned=True),
        "Chart": _chart_column(),
        "Expected R": st.column_config.NumberColumn(format="%+.2f"),
        "Latest quote": st.column_config.NumberColumn(format="%.2f"),
        "RS 3M %": st.column_config.NumberColumn("RS 3M vs NIFTY", format="%+.1f%%"),
        "Entry": st.column_config.NumberColumn(format="%.2f"),
        "Stop": st.column_config.NumberColumn(format="%.2f"),
        "Target 2R": st.column_config.NumberColumn("Target 2R (book)", format="%.2f"),
        "Target 3R": st.column_config.NumberColumn("Target 3R (stretch)", format="%.2f"),
        "2R hit rate %": st.column_config.NumberColumn("Past 2R hit rate", format="%.0f%%"),
        "Reasons": st.column_config.TextColumn(width="large"),
    }

    def _show(frame: pd.DataFrame) -> None:
        view = _with_tradingview_links(frame)
        st.dataframe(view, hide_index=True, width="stretch", column_config=config,
                     column_order=[c for c in SWING_COLUMNS if c in view.columns])

    st.markdown(f"**Swing picks: {len(picks)}**")
    if picks.empty:
        st.info("None of section 3's BULL stocks pass every swing rule today. That is a valid result: "
                "no trade is better than a weak one. See why below.")
    else:
        _show(picks)
        st.caption("Ranked by Expected R, then strength vs NIFTY. Entry is the last completed close; check "
                   "Live check before buying. Book profit at Target 2R, or move the stop to entry and hold "
                   f"for Target 3R. Exit if the stop is hit or by day {scan.get('holding_days', nse_days)}. Research only, "
                   "not advice; no rule set is 100% accurate.")
    others = table[~table["Status"].isin(RULES_PASS)]
    if not others.empty:
        with st.expander(f"Not picked ({len(others)}) and why"):
            _show(others)
    st.download_button("Download swing check CSV", table.to_csv(index=False), "fno_swing_picks.csv",
                       "text/csv", key="fno_swing_csv")


NSE_RULES = "NSE tab rules (official NSE data)"


# ----------------------------------------------------------------- render ----

def render() -> None:
    st.subheader("\U0001F4C8 F&O \u2014 Telegram calls & similar setups")
    st.caption(
        "Reads the configured Telegram channel (TG_GROUP in .env), maps option calls to a view "
        "(CE = bullish, PE = bearish), studies the technicals of the underlying at call time, "
        "then scans the F&O universe for similar setups."
    )

    have_calls = _render_calls()

    # Sections 2 and 3 need the calls file. Section 4 does not, so it must render
    # either way. Section 5 reads section 3's latest or saved scan.
    if have_calls:
        _render_study()
        _render_scan()
    else:
        st.caption("The quick-score board below works without Telegram calls.")

    st.divider()
    _render_quick_score()

    st.divider()
    _render_swing_picks()

