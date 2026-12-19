"""Shared Streamlit UI: pick swing stocks from a symbol list with a chosen rule set and holding period.

Used by the F&O tab (section 3's BULL list) and the NSE tab (analyzed scan stocks). Widget and
session-state keys are namespaced by `key` so both tabs keep independent results.
"""
from __future__ import annotations

import pandas as pd
import streamlit as st

import swing_rulesets as sr

COMPARE_ALL = "Compare all 4 rule sets"
ALT_COLUMNS = ["Symbol", "Chart", "Status", "Checks passed", "Entry", "Stop", "Risk %",
               "Target 2R", "Target 3R", "Exit by (approx)", "Past signals", "Target hit rate %", "Avg R",
               "Signal date", "Reasons"]


def _config() -> dict:
    from nse_tab import _chart_column

    price = st.column_config.NumberColumn(format="%.2f")
    return {
        "Symbol": st.column_config.TextColumn(pinned=True),
        "Chart": _chart_column(),
        "Entry": st.column_config.NumberColumn("Entry (last close)", format="%.2f"),
        "Stop": price, "Target 2R": st.column_config.NumberColumn("Target 2R (book)", format="%.2f"),
        "Target 3R": st.column_config.NumberColumn("Target 3R (stretch)", format="%.2f"),
        "Risk %": st.column_config.NumberColumn(format="%.1f%%"),
        "Target hit rate %": st.column_config.NumberColumn("Past target hit rate", format="%.0f%%"),
        "Avg R": st.column_config.NumberColumn("Past avg R", format="%+.2f"),
        "Reasons": st.column_config.TextColumn("Failed checks", width="large"),
    }


def _show(frame: pd.DataFrame) -> None:
    from nse_tab import _with_tradingview_links

    view = _with_tradingview_links(frame.drop(columns=[c for c in frame if c.startswith("_")]))
    st.dataframe(view, hide_index=True, width="stretch", column_config=_config(),
                 column_order=[c for c in ALT_COLUMNS if c in view.columns])


def rule_and_hold_selectors(key: str, extra_rules: tuple[str, ...] = ()) -> tuple[str, int, str]:
    c1, c2 = st.columns([2, 1])
    choice = c1.selectbox("Swing rule set", [*extra_rules, *sr.RULESETS, COMPARE_ALL], key=f"{key}_swing_rule")
    hold_label = c2.selectbox("Holding period", list(sr.HOLD_OPTIONS), key=f"{key}_swing_hold")
    return choice, sr.HOLD_OPTIONS[hold_label], hold_label


def render_rule_picks(symbols: list[str], choice: str, hold: int, hold_label: str, key: str) -> None:
    """Classic swing rule set on `symbols` (Yahoo Finance daily data, backtested per stock)."""
    if choice == COMPARE_ALL:
        st.caption("Runs all four rule sets below and shows which ones each stock passes. "
                   "A stock passing 2+ different rule sets has independent confirmation.")
        for name, (_, desc) in sr.RULESETS.items():
            st.caption(f"**{name}:** {desc}")
    else:
        st.caption(f"**{choice}:** {sr.RULESETS[choice][1]} Every rule set also requires: liquid stock, "
                   "NIFTY 50 above its 50-day EMA, stronger than NIFTY over 3 months, and a stop within "
                   f"{sr.MAX_RISK_PCT:.0f}% of price.")

    state = f"{key}_alt_res"
    if st.button("\U0001F3AF Find swing picks", type="primary", key=f"{key}_alt_go"):
        bar = st.progress(0.0, text="Downloading daily history")
        try:
            hist, bench = sr.fetch_histories(list(symbols), progress=lambda d, t, s: bar.progress(d / t, text=s))
        finally:
            bar.empty()
        if bench is None:
            st.warning("NIFTY 50 history unavailable: market and relative-strength checks were skipped.")
        # Keep raw history so changing the rule set or holding period re-analyzes without downloading again.
        st.session_state[state] = {
            "hist_at": pd.Timestamp.now(tz=sr.IST).strftime("%Y-%m-%d %H:%M"), "hist": hist, "bench": bench,
            "symbols": sorted(symbols),
        }

    res = st.session_state.get(state)
    if not res:
        return
    if res.get("symbols") != sorted(symbols):
        st.warning("The stock list changed since these results were made. Click **Find swing picks** again.")
    target_r = sr.target_r_for(hold)
    st.caption(f"Checked {res['hist_at']} IST on the last completed daily bar. Holding period: **{hold_label}**. "
               f"Past stats: each signal bought at next open, exit at the stop, at the {target_r:.0f}R target, "
               f"or after {hold} sessions.")
    tables = {name: sr.analyze(res["hist"], name, res["bench"], hold) for name in sr.RULESETS}

    if choice == COMPARE_ALL:
        _render_compare(tables, target_r, hold_label)
        return

    table = tables[choice]
    summary = sr.pooled_summary(table, target_r)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Picks today", int((table["Status"] == sr.PASS).sum()))
    c2.metric("Past trades (these stocks)", summary["trades"])
    c3.metric(f"Past {target_r:.0f}R hit rate", "—" if not summary["trades"] else f"{summary['hit_rate']:.0f}%")
    c4.metric("Past avg R per trade", "—" if not summary["trades"] else f"{summary['avg_r']:+.2f}")
    if summary["trades"] and summary["trades"] < 10:
        st.warning(f"Only {summary['trades']} past trades: too few to trust the track record.")
    picks = table[table["Status"] == sr.PASS]
    st.markdown(f"**Swing picks: {len(picks)}**")
    if picks.empty:
        st.info(f"No stock passes every **{choice}** check today. Try another rule set, or look at the "
                "NEAR stocks below (one check short) for your watchlist.")
    else:
        _show(picks)
        plan = ("Book profit at Target 2R, or move the stop to entry and hold for Target 3R." if target_r == 2 else
                "Move the stop to entry once price reaches Target 2R, then let it run to Target 3R.")
        st.caption(f"{plan} Exit if the stop is hit or by the Exit-by date ({hold} sessions). Research only, "
                   "not advice; no rule set is 100% accurate.")
    others = table[table["Status"] != sr.PASS]
    if not others.empty:
        with st.expander(f"Not picked ({len(others)}) and why", expanded=picks.empty):
            _show(others)
    st.download_button("Download CSV", table.drop(columns=[c for c in table if c.startswith("_")]).to_csv(
        index=False), f"{key}_swing_{choice.split()[0].lower()}.csv", "text/csv", key=f"{key}_alt_csv")


def _render_compare(tables: dict[str, pd.DataFrame], target_r: float, hold_label: str) -> None:
    from nse_tab import _chart_column, _with_tradingview_links

    rows: dict[str, dict] = {}
    for name, t in tables.items():
        for _, r in t.iterrows():
            row = rows.setdefault(r["Symbol"], {"Symbol": r["Symbol"]})
            row[name] = r["Status"] == sr.PASS
            row[f"{name} checks"] = r.get("Checks passed", "")
    cmp_ = pd.DataFrame(rows.values())
    cmp_["Rules passed"] = cmp_[list(tables)].sum(axis=1)
    cmp_ = cmp_.sort_values("Rules passed", ascending=False)
    stats = pd.DataFrame([{"Rule set": n, "Picks today": int((t["Status"] == sr.PASS).sum()),
                           **sr.pooled_summary(t, target_r)} for n, t in tables.items()])
    st.markdown(f"**Track record of each rule set on these stocks ({hold_label} hold)**")
    st.dataframe(stats.rename(columns={"trades": "Past trades", "hit_rate": "Target hit rate %",
                                       "win_rate": "Win rate %", "avg_r": "Avg R"}),
                 hide_index=True, width="stretch",
                 column_config={"Target hit rate %": st.column_config.NumberColumn(format="%.0f%%"),
                                "Win rate %": st.column_config.NumberColumn(format="%.0f%%"),
                                "Avg R": st.column_config.NumberColumn(format="%+.2f")})
    st.markdown(f"**Stocks passing at least one rule set: {int((cmp_['Rules passed'] > 0).sum())}**")
    st.dataframe(_with_tradingview_links(cmp_), hide_index=True, width="stretch",
                 column_config={"Symbol": st.column_config.TextColumn(pinned=True), "Chart": _chart_column()},
                 column_order=["Symbol", "Chart", "Rules passed",
                               *[c for n in tables for c in (n, f"{n} checks")]])
    st.caption("Pick a single rule set in the dropdown to see entry, stop and targets.")
