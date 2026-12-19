"""In-dashboard NSE screening, charts and automated execution-rule analysis."""
from __future__ import annotations

from datetime import datetime, time, timedelta
import math
import numbers
from urllib.parse import urlencode

import altair as alt
import pandas as pd
import streamlit as st

import scan_picks_log
from nse_workflow import (
    ACCUMULATION_WINDOW, BENCHMARK, BREAKOUT_WINDOW, CHASE_LIMIT_PCT, DEFAULT_MIN_TURNOVER_CR, DEFAULT_MIN_VOLUME,
    DEFAULT_HOLDING_DAYS, IST, MAX_CHOSEN_SECTORS, MAX_HOLDING_DAYS, MAX_PORTFOLIO_RISK_PCT, MAX_STRETCH_ATR,
    MIN_POOLED_TRADES, MIN_STOP_ATR, MIN_STOP_PCT, PRIOR_TRADES, RECENT_DAYS,
    SCAN_SCOPES, SECTOR_CHOICES, SECTOR_COUNTS, SHORT_SWING_DAYS,
    NSEClient, NSEError,
    download_eod_report, read_eod_report, run_automated_scan,
)

SHORTLIST_COLUMNS = ["Symbol", "Chart", "Status", "Expected R", "Day %", "Latest quote", "Live vs entry %",
                     "Live check", "RS 3M %", "Stretch (ATR)", "Avg value (₹ cr)",
                     "2R hit rate %", "Past signals", "Avg R",
                     "Setup", "Signal date", "Entry", "Stop", "Target 2R", "Target 3R", "Quantity", "Reasons"]
TOP_N_OPTIONS = {"All": None, "Top 5": 5, "Top 10": 10}
MIN_RELIABLE_SIGNALS = 5
RULES_PASS = ("PASSES FILTERS", "FILTERS PASS / NO SIZE")
GREEN, RED, AMBER = "#26a69a", "#ef5350", "#f0a202"


def _finite(value) -> bool:
    return isinstance(value, numbers.Real) and not isinstance(value, bool) and math.isfinite(value)


def _signed_color(value):
    if not _finite(value) or value == 0:
        return ""
    return f"color: {GREEN}" if value > 0 else f"color: {RED}"


def _live_check_color(value):
    if not isinstance(value, str):
        return ""
    if value.startswith("Below stop"):
        return f"color: {RED}"
    if value.startswith("Extended"):
        return f"color: {AMBER}"
    return f"color: {GREEN}" if value == "Within entry zone" else ""


def _tradingview_url(symbol: str) -> str:
    return f"https://www.tradingview.com/chart/?{urlencode({'symbol': f'NSE:{symbol}'})}"


def _with_tradingview_links(df: pd.DataFrame) -> pd.DataFrame:
    if "Symbol" not in df.columns or "Chart" in df.columns:
        return df
    linked = df.copy()
    linked.insert(linked.columns.get_loc("Symbol") + 1, "Chart",
                  linked["Symbol"].map(_tradingview_url))
    return linked


def _chart_column():
    return st.column_config.LinkColumn(
        "Chart", help="Open this NSE symbol on TradingView", display_text="📈", width="small",
    )


def _table(df, filename):
    column_config = {}
    if "Day %" in df.columns:
        column_config["Day %"] = st.column_config.NumberColumn(format="%.2f%%")
    display_df = _with_tradingview_links(df)
    if "Chart" in display_df.columns:
        column_config["Chart"] = _chart_column()
    st.dataframe(display_df, hide_index=True, width="stretch", column_config=column_config)
    st.download_button("Download CSV", df.to_csv(index=False), filename, "text/csv", key=filename)


def _shortlist(table: pd.DataFrame):
    c1, c2, c3 = st.columns(3)
    rules_only = c1.toggle("Passing only", key="nse_passing_only",
                           help="Show only stocks that pass every chart and risk rule, with or without sizing.")
    all_columns = c2.toggle("Show all columns", key="nse_all_columns")
    top = c3.selectbox("Show", list(TOP_N_OPTIONS), key="nse_top_n",
                       help="Rows are ranked by status, then Expected R, then 3-month relative strength. "
                            "Focus on the few best setups instead of trading every signal.")
    view = table[table["Status"].isin(RULES_PASS)] if rules_only else table
    if TOP_N_OPTIONS[top]:
        view = view.head(TOP_N_OPTIONS[top])
    if view.empty:
        st.info("No analyzed stock passes every rule. Turn off Passing only to see watch and excluded stocks.")
    else:
        view = _with_tradingview_links(view)
        signed = [c for c in ("Day %", "Live vs entry %", "Expected R", "RS 3M %") if c in view.columns]
        styler = view.style.map(_signed_color, subset=signed)
        if "Live check" in view.columns:
            styler = styler.map(_live_check_color, subset=["Live check"])
        st.dataframe(
            styler, hide_index=True, width="stretch",
            column_order=None if all_columns else [c for c in SHORTLIST_COLUMNS if c in view.columns],
            column_config={
                "Symbol": st.column_config.TextColumn(pinned=True),
                "Chart": _chart_column(),
                "Day %": st.column_config.NumberColumn(format="%.2f%%"),
                "Live vs entry %": st.column_config.NumberColumn(
                    format="%.2f%%", help="Latest quote compared with the completed-candle reference entry."),
                "Latest quote": st.column_config.NumberColumn(format="%.2f"),
                "Entry": st.column_config.NumberColumn(format="%.2f"),
                "Stop": st.column_config.NumberColumn(format="%.2f"),
                "Target 2R": st.column_config.NumberColumn("Target 2R (book)", format="%.2f"),
                "Signal date": st.column_config.TextColumn(
                    help="Breakout or pullback candle. Entry is still the latest completed close."),
                "Target 3R": st.column_config.NumberColumn("Target 3R (stretch)", format="%.2f"),
                "2R hit rate %": st.column_config.ProgressColumn(
                    "Past 2R hit rate", min_value=0, max_value=100, format="%.0f%%",
                    help="Share of this stock's past full-rule signals in the last year that reached Target 2R "
                         f"before the stop within the holding window. Treat fewer than {MIN_RELIABLE_SIGNALS} "
                         "past signals as anecdotal."),
                "Past signals": st.column_config.NumberColumn(help="Closed past trades behind the hit rate."),
                "Avg R": st.column_config.NumberColumn(
                    format="%.2f", help="Average result per past trade, in multiples of the planned risk."),
                "Expected R": st.column_config.NumberColumn(
                    format="%+.2f",
                    help=f"This stock's past Avg R blended with the whole scan's average, as if it had "
                         f"{PRIOR_TRADES} extra trades at the universe average. Small samples can't dominate. "
                         "After costs. Higher is better; below 0 means the setup lost money historically."),
                "RS 3M %": st.column_config.NumberColumn(
                    "RS 3M vs NIFTY", format="%+.1f%%",
                    help=f"3-month return minus the {BENCHMARK} 3-month return. Positive means outperforming."),
                "Stretch (ATR)": st.column_config.NumberColumn(
                    format="%.1f", help="How far the close is above EMA20, in ATR14 units. High means chasing."),
                "Avg value (₹ cr)": st.column_config.NumberColumn(
                    "Avg value (₹ cr)", format="%.1f", help="20-day average daily traded value in crore rupees."),
                "Reasons": st.column_config.TextColumn(width="large"),
            },
        )
    st.download_button("Download CSV", table.to_csv(index=False), "nse_automated_analysis.csv",
                       "text/csv", key="nse_automated_analysis.csv")


def _price_chart(frame: pd.DataFrame, summary: dict):
    chart_data = frame.tail(90)
    base = alt.Chart(chart_data).encode(x=alt.X("Date:T", title="Trading date"))
    color = alt.condition("datum.Close >= datum.Open", alt.value("#26a69a"), alt.value("#ef5350"))
    wick = base.mark_rule().encode(
        y=alt.Y("Low:Q", scale=alt.Scale(zero=False), title="Price (INR)"),
        y2="High:Q", color=color,
        tooltip=["Date:T", "Open:Q", "High:Q", "Low:Q", "Close:Q", "Volume:Q"],
    )
    body = base.mark_bar(size=5).encode(y="Open:Q", y2="Close:Q", color=color)
    lines_data = chart_data.melt("Date", ["EMA20", "EMA50", "Resistance"],
                                var_name="Line", value_name="Price")
    lines = alt.Chart(lines_data).mark_line().encode(
        x="Date:T", y="Price:Q", color=alt.Color("Line:N", title="Indicator"),
        tooltip=["Date:T", "Line:N", alt.Tooltip("Price:Q", format=".2f")],
    )
    layers = wick + body + lines
    levels = [{"Level": name, "Price": summary[name]} for name in ("Entry", "Stop", "Target 2R", "Target 3R")
              if _finite(summary.get(name))]
    if levels:
        rules = alt.Chart(pd.DataFrame(levels)).mark_rule(strokeDash=[5, 4], color="#999999").encode(
            y="Price:Q", tooltip=["Level:N", alt.Tooltip("Price:Q", format=".2f")],
        )
        layers = layers + rules
    st.altair_chart(layers.properties(height=360).interactive(), width="stretch")
    c1, c2 = st.columns(2)
    with c1:
        st.caption("Traded volume and its prior 20-session average")
        st.line_chart(chart_data.set_index("Date")[["Volume", "Prior 20D volume"]], height=180)
    with c2:
        st.caption("Delivery percentage and its prior 20-session norm")
        st.line_chart(chart_data.set_index("Date")[["Delivery %", "Prior 20D delivery %"]], height=180)


def _stock_detail(scan):
    table = scan["results"]
    if table.empty:
        return
    symbol = st.selectbox("Inspect stock inside dashboard", table["Symbol"].tolist(), key="nse_inspect")
    detail = scan["details"][symbol]
    summary = detail["summary"]
    st.subheader(f"{symbol} - {summary['Status']}")
    st.write(summary["Reasons"])
    quote, day, gap = summary.get("Latest quote"), summary.get("Day %"), summary.get("Live vs entry %")
    c1, c2, c3 = st.columns(3)
    c1.metric("Latest quote (INR)", f"{quote:,.2f}" if _finite(quote) else "—",
              delta=f"{day:.2f}% today" if _finite(day) else None)
    c2.metric("Live vs reference entry", f"{gap:+.2f}%" if _finite(gap) else "—")
    c3.metric("Live check", summary.get("Live check") or "—")
    for error in detail["errors"]:
        st.error(error)
    frame = detail["history"]
    if not frame.empty:
        st.caption(f"Completed-candle analysis: {summary['Analysis date']}. "
                   f"Latest market quote: INR {summary['Latest quote']:,.2f}. "
                   "Reference entry is the latest completed close, not a live fill.")
        _price_chart(frame, summary)
        long_hold = str(summary.get("Hold mode", "")).startswith("Up to")
        rules = [
            {"Rule": f"{BENCHMARK} above rising 50-day EMA and 200-day EMA", "Pass": summary.get("Market passed")},
            {"Rule": f"Outperforming {BENCHMARK} over 3 months (and 6 months)", "Pass": summary.get("RS passed")},
            {"Rule": "Above rising EMA20 and EMA50", "Pass": summary["Trend passed"]},
            {"Rule": f"Breakout in the last {BREAKOUT_WINDOW} sessions still holding, or low-volume EMA20 pullback",
             "Pass": summary["Setup"] != "None"},
            {"Rule": "Not extended too far above EMA20", "Pass": summary.get("Extension passed")},
            {"Rule": "Breakout-day volume vs 1W/2W averages", "Pass": summary["Volume passed"]},
            {"Rule": "Breakout-day delivery vs minimum and 20-day average", "Pass": summary["Delivery passed"]},
            {"Rule": "Enough average daily traded value", "Pass": summary.get("Liquidity passed")},
            {"Rule": "No reported surveillance flag", "Pass": summary["Surveillance"] == "No indicator reported"},
            {"Rule": "No scheduled holding-window events", "Pass": summary["Events"] == "No scheduled events reported"},
        ]
        if long_hold:
            rules.insert(3, {"Rule": "Weekly close above rising 10-week EMA (long hold)",
                             "Pass": summary["Weekly trend passed"]})
        st.dataframe(pd.DataFrame(rules), hide_index=True, width="stretch")
        if summary["Entry"] is not None:
            has_stretch = _finite(summary.get("Target 3R"))
            cols = st.columns(4 if has_stretch else 3)
            cols[0].metric("Reference entry (INR)", f"{summary['Entry']:,.2f}")
            cols[1].metric("Derived stop (INR)", f"{summary['Stop']:,.2f}")
            cols[2].metric("Book-profit target at 2R (INR)", f"{summary['Target 2R']:,.2f}")
            if has_stretch:
                cols[3].metric("Stretch target at 3R (INR)", f"{summary['Target 3R']:,.2f}")
            if summary.get("Exit plan"):
                st.info(summary["Exit plan"], icon=":material/flag:")
            st.caption(f"Stop basis: {summary['Stop reference']}, buffered 0.1% lower. "
                       "Targets are arithmetic risk-planning levels, not price forecasts.")
            if summary["Quantity"] is not None:
                st.write(f"Maximum whole shares: **{summary['Quantity']}** | "
                         f"Planned loss: **INR {summary['Planned risk']:,.2f}** | "
                         f"Account risk: **{summary['Account risk %']:.2f}%** | "
                         f"Capital: **INR {summary['Capital required']:,.2f}**")
        with st.expander("Daily OHLC, EMA, volume and delivery calculations"):
            _table(frame, f"nse_{symbol}_daily_analysis.csv")
    risk = detail["risk"]
    st.write(f"Surveillance: **{risk['Surveillance']}** | Corporate events: **{risk['Events']}**")
    if risk.get("Info flags"):
        st.warning(f"NSE informational flag: {risk['Info flags']}. This does not restrict trading or exclude "
                   "the stock, but it signals a stretched valuation or a fast recent move. Consider a smaller size.",
                   icon=":material/info:")
    if risk["event_rows"]:
        st.dataframe(pd.DataFrame(risk["event_rows"]), hide_index=True, width="stretch")


def _fmt(value, spec: str, suffix: str = "") -> str:
    return f"{value:{spec}}{suffix}" if _finite(value) else "—"


def _market_panel(scan):
    market, breadth = scan.get("market"), scan.get("breadth")
    if not market and not breadth:
        return
    st.subheader("Market filter")
    c1, c2, c3, c4 = st.columns(4)
    if market:
        c1.metric(f"{BENCHMARK} trend", "Uptrend" if market["Uptrend"] else "Not in uptrend",
                  help="Close above a rising 50-day EMA and above the 200-day EMA. Most swing breakouts fail "
                       "when the market is falling, so new entries wait for this to pass.")
        c2.metric(f"{BENCHMARK} close", _fmt(market["Close"], ",.2f"), help=f"Completed session {market['Date']}")
        c3.metric("vs 50-day EMA", _fmt((market["Close"] / market["EMA50"] - 1) * 100, "+.1f", "%"))
    if breadth:
        c4.metric(f"{breadth.get('Index', 'NIFTY 500')} advancing today",
                  _fmt(breadth.get("Advancing %"), ".0f", "%"),
                  help=f"{breadth.get('Advances')} up, {breadth.get('Declines')} down. One day of breadth is "
                       "noisy, so this is context only.")
    if market and not market["Uptrend"]:
        st.warning(f"{BENCHMARK} is not in an uptrend. The scanner holds new entries until it is.",
                   icon=":material/trending_down:")


def _universe_panel(scan):
    universe = scan.get("universe")
    if not universe:
        return
    st.subheader("How these rules did across all analyzed stocks")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Closed past trades", universe["Trades"], help=f"From {universe['Stocks']} stocks")
    c2.metric("Reached 2R before the stop", _fmt(universe["2R hit rate %"], ".0f", "%"))
    c3.metric("Average result (after costs)", _fmt(universe["Avg R"], "+.2f", "R"),
              help="Above 0 means the rules made money on average, even with less than half the trades winning.")
    c4.metric(f"Last {RECENT_DAYS} days", _fmt(universe["Recent avg R"], "+.2f", "R"),
              delta=(f"{universe['Recent avg R'] - universe['Earlier avg R']:+.2f}R vs earlier"
                     if _finite(universe["Recent avg R"]) and _finite(universe["Earlier avg R"]) else None),
              help=f"{universe['Recent trades']} recent vs {universe['Earlier trades']} earlier trades. "
                   "A big drop means the setup is working less well in current conditions.")
    if universe["Trades"] < MIN_POOLED_TRADES:
        st.caption(f"Fewer than {MIN_POOLED_TRADES} pooled trades: analyze more stocks for a more reliable picture.")
    st.caption("Caution: this replays only stocks that are strong and near their high today, so it overstates "
               "how the rules did on every stock that once looked like this. The live pick tracker below is "
               "the unbiased check.")


def _allocation_panel(scan):
    allocation = scan.get("allocation")
    if not allocation:
        return
    c1, c2, c3 = st.columns(3)
    c1.metric("Sized picks", allocation["Sized picks"],
              help="Passing picks are sized best-first against one shared cash balance.")
    c2.metric("Capital committed (INR)", f"{allocation['Capital committed']:,.0f}",
              help=f"Cash left: INR {allocation['Cash left']:,.0f}")
    c3.metric("Total planned risk", f"{allocation['Total risk %']:.2f}%",
              help=f"Sum of planned losses if every sized pick hits its stop. Capped at "
                   f"{allocation['Risk cap %']:g}% of equity; lower-ranked picks beyond the cap get no size.")


def _pick_tracker_panel():
    with st.expander("📒 Live pick tracker (forward test of this scanner)"):
        st.caption("Every rule-passing pick is logged when a scan runs. Grading replays each one on the "
                   "sessions after it was logged: buy at the next open (skipped if it gaps below the stop or "
                   f"over {CHASE_LIMIT_PCT:g}% above entry), then stop, 2R target or time exit, after costs. "
                   "Prices come from Yahoo Finance.")
        if st.button("Grade logged picks", key="nse_grade_picks"):
            bar = st.progress(0, text="Grading picks")
            try:
                attempted, graded = scan_picks_log.grade_picks(
                    progress_cb=lambda n, total, sym: bar.progress(n / total, text=f"Grading {sym}"))
                st.success(f"Checked {attempted} open pick(s); {graded} finished.")
            finally:
                bar.empty()
        card = scan_picks_log.scorecard()
        if not card["Logged"]:
            st.info("No picks logged yet. Run a scan; rule-passing stocks are recorded automatically.")
            return
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Closed trades", card["Closed"],
                  help=f"{card['Logged']} logged, {card['Open']} still open, {card['Skipped']} skipped or void.")
        c2.metric("Reached 2R", _fmt(card["2R hit rate %"], ".0f", "%"))
        c3.metric("Live average R", _fmt(card["Avg R"], "+.2f", "R"))
        c4.metric("Expected R at scan time", _fmt(card["Predicted Expected R"], "+.2f", "R"),
                  help="What the backtest predicted for the same picks. Live well below this means the "
                       "backtest is too optimistic.")
        if card["Closed"] < 20:
            st.caption("Fewer than 20 closed trades: too few to judge the scanner yet.")
        if not card["by_setup"].empty:
            st.dataframe(card["by_setup"], hide_index=True, width="stretch")


def _eod_panel(now):
    with st.expander("Bulk NSE EOD reports - download or analyze here"):
        st.caption("Combined Full Bhavcopy and Security Deliverable CSV/ZIP. "
                   "Reports without delivery data cannot confirm accumulation.")
        report_day = st.date_input("Report date", now.date() - timedelta(days=1),
                                  max_value=now.date(), key="nse_report_day")
        if st.button("Fetch full bhavcopy + security delivery", key="nse_eod_fetch"):
            st.session_state.pop("nse_eod", None)
            try:
                if report_day == now.date() and now.time() < time(18):
                    raise NSEError("Today's final EOD report is not requested before 18:00 IST.")
                with st.spinner("Downloading official combined EOD report..."):
                    content = download_eod_report(report_day)
                    frame = read_eod_report(content, "report.csv")
                    if set(frame["Date"].dt.date) != {report_day}:
                        raise NSEError("Downloaded report dates do not match the requested trading date.")
                    st.session_state["nse_eod"] = (content, frame, f"sec_bhavdata_full_{report_day:%d%m%Y}.csv")
            except NSEError as exc:
                st.error(str(exc))
        uploaded = st.file_uploader("Upload official delivery CSV / ZIP", type=["csv", "zip"], key="nse_report_upload")
        report = st.session_state.get("nse_eod")
        if uploaded:
            try:
                report = (uploaded.getvalue(), read_eod_report(uploaded.getvalue(), uploaded.name), uploaded.name)
            except NSEError as exc:
                st.error(str(exc))
                report = None
        if report:
            content, frame, name = report
            threshold = st.slider("Bulk delivery shortlist threshold (%)", 45, 100, 50, key="nse_eod_threshold")
            st.caption(f"Report: {name}. This is a delivery shortlist, not a chart-confirmed trade. "
                       "Uploaded reports are not authenticated.")
            _table(frame[frame["Delivery %"] >= threshold], "nse_eod_delivery_shortlist.csv")
            st.download_button("Download original report", content, name, key="nse_eod_original")


def _rule_picks_section(scan):
    """Re-check the scan's analyzed stocks with a chosen classic swing rule set and holding period."""
    from swing_picks_ui import render_rule_picks, rule_and_hold_selectors

    st.divider()
    st.subheader("Swing picks by rule set (hold 20 days to 3 months)")
    table = scan["results"]
    if table.empty:
        st.info("The scan analyzed no stocks, so there is nothing to check with other rule sets.")
        return
    keep = table["Status"] != "EXCLUDED"
    symbols = list(dict.fromkeys(table.loc[keep, "Symbol"].astype(str)))
    st.caption(f"Uses the {len(symbols)} stocks analyzed by the scan above"
               f"{f', skipping {int((~keep).sum())} EXCLUDED (surveillance or company event)' if (~keep).any() else ''}. "
               "Choose a rule set and how long you plan to hold.")
    if not symbols:
        st.info("Every analyzed stock was EXCLUDED, so none are left to check.")
        return
    choice, hold, hold_label = rule_and_hold_selectors("nse")
    render_rule_picks(symbols, choice, hold, hold_label, key="nse")


def render():
    st.header("NSE automated swing scanner")
    st.caption("Sector selection, stock screening, delivery, surveillance, corporate events and chart execution "
               "rules run inside this dashboard. Use the optional TradingView links to open charts.")
    now = datetime.now(IST)
    scope = st.radio("Scan universe", SCAN_SCOPES, horizontal=True, key="nse_auto_scope",
                     help="Leading sectors: auto-pick the strongest positive sectors. "
                          "Chosen sectors: scan sectors you pick. NIFTY 500: scan the whole index.")
    with st.form("nse_automated_form"):
        c1, c2 = st.columns([2, 1])
        count, chosen = 3, []
        if scope == "Leading sectors":
            count = c1.selectbox("Strongest sectors", SECTOR_COUNTS, key="nse_auto_sector_count",
                                 help="How many of the top-ranked sectors (positive on both day and 30-day) "
                                      "to scan. Fewer = more focused; more = more candidates.")
        elif scope == "Chosen sectors":
            chosen = c1.multiselect("Sectors to scan", SECTOR_CHOICES, max_selections=MAX_CHOSEN_SECTORS,
                                    key="nse_auto_sectors",
                                    help=f"Pick 1-{MAX_CHOSEN_SECTORS}. You are warned if a chosen sector "
                                         "is not in an uptrend.")
        else:
            c1.caption("NIFTY 500: sector count does not apply.")
        limit = c2.number_input("Maximum near-high stocks to analyze", 1, 500, 20, key="nse_auto_limit")
        c1, c2, c3 = st.columns(3)
        distance = c1.slider("Within 52-week high (%)", 2.0, 5.0, 5.0, 0.5, key="nse_auto_distance")
        volume = c2.number_input("Breakout volume multiple (1W and 2W)", 1.5, 20.0, DEFAULT_MIN_VOLUME, 0.5,
                                 key="nse_auto_volume")
        delivery = c3.number_input("Minimum delivery (%)", 45.0, 100.0, 50.0, 1.0, key="nse_auto_delivery")
        c1, c2, c3 = st.columns(3)
        account = c1.number_input("Account equity (INR; 0 skips sizing)", min_value=0.0, value=0.0,
                                  step=1000.0, key="nse_auto_account")
        cash = c2.number_input("Available cash (INR)", min_value=0.0, value=0.0,
                               step=1000.0, key="nse_auto_cash")
        risk = c3.slider("Maximum account risk per trade (%)", 1.0, 2.0, 1.0, 0.1, key="nse_auto_risk")
        c1, c2, c3 = st.columns(3)
        entry = c1.date_input("Planned entry date", now.date(), min_value=now.date(), key="nse_auto_entry")
        holding = c2.slider("Maximum holding window (calendar days)", 3, MAX_HOLDING_DAYS, DEFAULT_HOLDING_DAYS,
                            key="nse_auto_holding",
                            help=f"The longest you may hold. Corporate events are checked across this window. "
                                 f"Above {SHORT_SWING_DAYS} days, the scanner also requires a rising weekly trend, "
                                 "uses a wider ATR-based stop and adds a 3R stretch target. "
                                 "You can still book profit earlier at Target 2R.")
        mode = c3.selectbox("Data transport", ["Auto", "API only", "Playwright"], key="nse_auto_mode",
                            help="Auto tries official NSE APIs, then a background headless Chromium session. "
                                 "If NSE blocks both, data remains unverified.")
        c1, c2, _ = st.columns(3)
        turnover = c1.number_input("Minimum avg daily traded value (₹ crore)", 0.0, 1000.0,
                                   DEFAULT_MIN_TURNOVER_CR, 1.0, key="nse_auto_turnover",
                                   help="20-day average of price x volume. Thinly traded stocks gap and slip "
                                        "past stops. 0 turns this check off.")
        stretch = c2.slider("Max stretch above EMA20 (ATR)", 1.5, 5.0, MAX_STRETCH_ATR, 0.5, key="nse_auto_stretch",
                            help="Skip stocks that already ran far above their 20-day average; wait for a pullback.")
        submitted = st.form_submit_button("Run complete NSE analysis", type="primary")
    st.caption("Scans the strongest 1-5 positive daily/30-day indices, sectors you choose, or NIFTY 500. "
               "Near-high stocks are prioritized by available live volume ratios, then distance to the high. "
               "Negative daily moves remain eligible for pullback analysis. The selected limit is explicit; "
               "unprocessed stocks are reported, not silently discarded.")
    if submitted:
        st.session_state.pop("nse_automated_scan", None)
        st.session_state.pop("nse_inspect", None)
        bar = st.progress(0, text="Selecting leading sectors")
        def progress(done, total, text):
            bar.progress(done / total if total else 0, text=text)
        settings = {
            "scope": scope, "sector_count": count, "chosen_sectors": list(chosen), "max_stocks": int(limit),
            "max_distance": distance, "min_volume": volume, "threshold": delivery,
            "account": account, "cash": cash, "risk_pct": risk,
            "entry_date": entry, "holding_days": holding,
            "min_turnover_cr": turnover, "max_stretch_atr": stretch,
        }
        try:
            with NSEClient(mode) as client:
                scan = run_automated_scan(client, **settings, now=now, progress=progress)
                scan["settings"] = settings
                st.session_state["nse_automated_scan"] = scan
        except NSEError as exc:
            st.error(f"NSE analysis could not complete: {exc}")
        finally:
            bar.empty()
        scan = st.session_state.get("nse_automated_scan")
        if scan:
            try:
                added = scan_picks_log.log_picks(scan, settings)
                if added:
                    st.toast(f"Logged {added} new rule-passing pick(s) to the live tracker.")
            except OSError as exc:
                st.warning(f"Could not write the live pick log: {exc}")
    scan = st.session_state.get("nse_automated_scan")
    if scan:
        settings = scan["settings"]
        st.caption(f"Saved scan: {scan['created_ist']} | indices: {', '.join(scan['selected']) or 'none'} | "
                   f"expected completed report: {scan['expected_eod']} | entry: {settings['entry_date']} "
                   f"+ {settings['holding_days']} days. Changed settings apply after rerunning.")
        if scan["created_ist"][:10] != now.date().isoformat():
            st.warning("This is an older saved scan. Rerun before relying on its signals or event checks.")
        for warning in scan["warnings"]:
            st.warning(warning)
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Near-high stocks", scan["eligible_count"])
        c2.metric("Analyzed", scan["analyzed_count"])
        table = scan["results"]
        passing = int((table["Status"] == "PASSES FILTERS").sum()) if not table.empty else 0
        c3.metric("All rules + sizing pass", passing)
        c4.metric("Not yet analyzed", scan["deferred_count"])
        _market_panel(scan)
        st.subheader("Automated shortlist and reasons")
        if table.empty:
            st.info("No stocks met the selected universe / near-high screen. No trade has been manufactured.")
        else:
            st.caption("Rules use the latest completed candle; Day % and Live check use the latest NSE quote. "
                       f"Live check flags quotes at or below the stop, or more than {CHASE_LIMIT_PCT:g}% "
                       "above the reference entry. Click a column header to sort.")
            if "Live check" not in table.columns:
                st.warning("This saved scan predates live price checks. Rerun it to include them.")
            else:
                stale = table["Status"].isin(RULES_PASS) & ~table["Live check"].isin(["Within entry zone"])
                if stale.any():
                    st.warning(f"{int(stale.sum())} rule-passing stock(s) are invalidated, extended or unconfirmed "
                               "at the latest quote. Review Live check before planning an entry.")
            _shortlist(table)
            _allocation_panel(scan)
            _universe_panel(scan)
            _stock_detail(scan)
        with st.expander("Sector rankings"):
            _table(scan["sectors"], "nse_sector_rankings.csv")
        with st.expander("Pre-open matched-order context"):
            st.caption(f"NSE snapshot: {scan['preopen_timestamp'] or 'unavailable'}. "
                       "Positive gaps with at least 100,000 matched shares in the chosen universe. "
                       "Only review as pre-open context at 09:08-09:15 IST; it does not prove institutional buying.")
            _table(scan["preopen"], "nse_preopen.csv")
        with st.expander("Source provenance and retrieval times"):
            st.dataframe(pd.DataFrame(scan["audit"]), hide_index=True, width="stretch")
        _rule_picks_section(scan)
    else:
        st.info("Click Run complete NSE analysis. The project will fetch and evaluate the data for you here.")
    _pick_tracker_panel()
    with st.expander("Automated rules and limitations"):
        st.markdown(
            f"- **Market:** {BENCHMARK} must close above a rising 50-day EMA and above its 200-day EMA. "
            "Otherwise setups are shown as WATCH and no new entries are suggested.\n"
            f"- **Relative strength:** the stock must beat {BENCHMARK} over 3 months, and over 6 months when "
            "that much history exists.\n"
            "- **Liquidity:** 20-day average traded value must meet the selected crore minimum, "
            "otherwise the stock is EXCLUDED.\n"
            "- **Extension:** the close must be within the selected ATR multiple of EMA20, so you don't chase.\n"
            "- **Trend:** close above EMA20 and EMA50, both higher than the preceding session.\n"
            "- **Breakout:** a bullish daily close above the prior 20-session high within the last "
            f"{BREAKOUT_WINDOW} sessions, with every close since then still above both that high and the "
            "breakout candle low. On the breakout day, volume must be at least the selected multiple of the "
            "prior 5/10-session averages, and delivery at least the selected minimum and at or above its "
            "preceding 20-session average.\n"
            "- **Pullback:** low within 1% of EMA20, close above EMA20, volume <=80% of its prior "
            f"20-session average, after any bullish 20-session-high breakout in the preceding {ACCUMULATION_WINDOW} "
            "sessions.\n"
            "- **Entry:** the latest completed close, even when the breakout was a few sessions earlier.\n"
            "- **Stop:** 0.1% below the breakout low or the pullback's recent 5-session low, but never closer "
            f"than {MIN_STOP_ATR:g}x ATR14 or {MIN_STOP_PCT:g}% below entry (tighter stops are noise and "
            "costs eat the reward). **Target:** an indicative 2R planning level, not a forecast.\n"
            f"- **Holds over {SHORT_SWING_DAYS} days (up to {MAX_HOLDING_DAYS}):** the weekly close must also be "
            "above a rising 10-week EMA. The stop is at least 2x ATR14 below entry, so normal daily swings "
            "do not stop you out early. Book profit at 2R, or move the stop to entry and hold for the 3R "
            "stretch target. Exit by the last day of the window.\n"
            "- **Risk:** exclude reported surveillance flags and holding-window board meetings and corporate "
            "actions. A plain cash dividend is noted, not excluded. "
            "Failed feeds and incomplete/stale histories are unverified, never a pass.\n"
            "- **Sizing:** passing picks are sized best-first from one shared cash balance, and total planned "
            f"risk across them is capped at {MAX_PORTFOLIO_RISK_PCT:g}% of equity.\n"
            "- **Ranking:** passing stocks are ordered by Expected R (past average result after costs, blended "
            f"with the whole scan's average as if it had {PRIOR_TRADES} extra trades; needs "
            f"{MIN_POOLED_TRADES} pooled trades), then 3-month relative strength. Use Top 5/10 to focus.\n"
            "- **Backtest:** replays the same market, relative-strength, trend, setup, extension, liquidity, "
            "near-52-week-high and sector-uptrend rules day by day. It only covers stocks near their high today, "
            "so it flatters the rules; the live pick tracker is the honest check.\n"
            "- **No rule set is 100% accurate.** A good swing system wins 40-55% of trades and makes money "
            "because winners (2R) are bigger than losers (1R). Always use the stop."
        )
        st.caption("NSE history supplies the OHLC, volume and delivery data. One year is fetched for EMA warmup; "
                   "at least 51 completed candles are required. Today's candle is excluded until 18:00 IST. "
                   "Live volume gainers cover only 25 names, so missing ratios are recomputed from full daily history. "
                   "Prices are back-adjusted for splits and bonuses using NSE corporate actions; a stock with an "
                   "unexplained overnight drop of 30% or more is left unverified. "
                   "Sizing is rounded down, cash-capped and excludes fees, slippage and gaps. "
                   "Research only; no order is placed.")
    _eod_panel(now)
