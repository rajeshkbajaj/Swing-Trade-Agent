"""Quick Score section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import config
import sector_lookup
import streamlit as st
from swing_scorer import StockScore
from swing_scorer import analyze
from swing_scorer import analyze_bearish
from swing_scorer import enrich_fundamentals

def render(*, _persist_dashboard_state, _render_quick_score_results, _score_all, _show_exception, section) -> None:
    section("⚡ Quick Score · Top 10 Bullish + Top 10 Bearish")
    st.caption(
        "Paste comma-separated stock symbols to rank swing-trade candidates on both sides. "
        "Or select symbols from your Data sources (left sidebar). "
        "The tab returns the top 10 bullish long setups and top 10 bearish short/avoid setups with entry, stop, target, and reasons."
    )

    # Build sources from session state (same as Scan tab)
    qs_sources: dict[str, list[str]] = {}
    qs_source_titles = {}

    if st.session_state.get("nifty50_symbols"):
        qs_sources["nifty50"] = st.session_state["nifty50_symbols"]
        qs_source_titles["nifty50"] = "🏦 Nifty 50 only"
    if st.session_state.get("chartink_url_symbols"):
        qs_sources["chartink_url"] = st.session_state["chartink_url_symbols"]
        qs_source_titles["chartink_url"] = "🌐 Chartink URL"
    if st.session_state.get("api_symbols"):
        qs_sources["api_clause"] = st.session_state["api_symbols"]
        qs_source_titles["api_clause"] = "📡 Broad API clause"

    # Add multi-links
    for _ln in st.session_state.get("chartink_links", []):
        _nm = _ln.get("name")
        _syms = st.session_state.get("chartink_link_symbols", {}).get(_nm)
        if _nm and _syms:
            _key = f"link:{_nm}"
            qs_sources[_key] = _syms
            qs_source_titles[_key] = f"📡 {_nm}"

    if "qs_input_value" not in st.session_state:
        st.session_state["qs_input_value"] = ""
    if "qs_input_textarea" not in st.session_state:
        st.session_state["qs_input_textarea"] = st.session_state["qs_input_value"]

    # Data sources section
    if qs_sources:
        st.subheader("📊 Available Data Sources")
        ds_cols = st.columns(len(qs_sources))
        for col, (src_key, syms) in zip(ds_cols, qs_sources.items()):
            with col:
                with st.container(border=True):
                    st.markdown(f"**{qs_source_titles[src_key]}**")
                    st.metric("Symbols", len(syms))
                    if st.button(f"📋 Use these {len(syms)}", key=f"qs_use_{src_key}", use_container_width=True):
                        _picked = ",".join(syms)
                        st.session_state["qs_input_value"] = _picked
                        st.session_state["qs_input_textarea"] = _picked
                        st.session_state.pop("qs_results", None)
                        st.session_state.pop("qs_bullish_results", None)
                        st.session_state.pop("qs_bearish_results", None)
                        _persist_dashboard_state()
                    with st.expander(f"View {len(syms)} symbols", expanded=False):
                        st.write(", ".join(syms))

    st.divider()

    # Input section
    st.subheader("🔍 Manual Input")

    col1, col2 = st.columns([3, 1])
    with col1:
        qs_input = st.text_area(
            "Symbols (comma-separated)",
            placeholder="e.g. TCS,INFY,HDFCBANK,RELIANCE,ITC\nor use 'Use these' buttons above",
            height=80,
            key="qs_input_textarea"
        )
        # Sync textarea to session state
        st.session_state["qs_input_value"] = qs_input

    with col2:
        st.write("")
        st.write("")
        qs_run = st.button("🎯 Score Now", use_container_width=True, type="primary", key="qs_run")

    # Clear button
    if st.button("🗑️ Clear", use_container_width=False, key="qs_clear"):
        st.session_state["qs_input_value"] = ""
        st.session_state["qs_input_textarea"] = ""
        st.session_state.pop("qs_results", None)
        st.session_state.pop("qs_bullish_results", None)
        st.session_state.pop("qs_bearish_results", None)
        _persist_dashboard_state()
        st.rerun()

    if qs_run:
        qs_input_trimmed = st.session_state.get("qs_input_textarea", "").strip()
        if not qs_input_trimmed:
            st.warning("⚠️ Please enter at least one symbol or use 'Use these' buttons above.")
        else:
            # Parse symbols
            raw_syms = [s.strip().upper() for s in qs_input_trimmed.split(",")]
            syms = [s for s in raw_syms if s]

            if not syms:
                st.error("No valid symbols entered.")
            else:
                st.info(f"📊 Scoring {len(syms)} symbol(s) for bullish and bearish swing setups...")
                bullish_scored: list[StockScore] | None = None
                bearish_scored: list[StockScore] | None = None
                with st.spinner(f"Scoring {len(syms)} stock(s) both ways…"):
                    try:
                        bullish_scored = _score_all(syms, config.MAX_WORKERS, "quick_bullish", analyzer=analyze)
                        bearish_scored = _score_all(syms, config.MAX_WORKERS, "quick_bearish", analyzer=analyze_bearish)
                    except Exception as e:
                        _show_exception("Quick Score failed", e)

                bullish_scored = sorted(bullish_scored or [], key=lambda r: r.score, reverse=True)[:10]
                bearish_scored = sorted(bearish_scored or [], key=lambda r: r.score, reverse=True)[:10]

                if bullish_scored or bearish_scored:
                    # Tag sectors
                    try:
                        all_syms_qs = sorted({s.symbol for s in [*bullish_scored, *bearish_scored]})
                        sectors_map_qs = sector_lookup.get_sectors(all_syms_qs)
                        for _s in [*bullish_scored, *bearish_scored]:
                            if not getattr(_s, "sector", None):
                                _s.sector = sectors_map_qs.get(_s.symbol)
                    except Exception:
                        pass

                    # Enrich bullish candidates only; bearish ranking is intentionally technical.
                    try:
                        enrich_fundamentals(bullish_scored)
                    except Exception as _e:
                        st.caption(f"[dim]Fundamentals enrichment skipped: {_e}[/]")

                    bullish_scored.sort(key=lambda r: r.score, reverse=True)
                    bearish_scored.sort(key=lambda r: r.score, reverse=True)
                    st.session_state["qs_results"] = bullish_scored
                    st.session_state["qs_bullish_results"] = bullish_scored
                    st.session_state["qs_bearish_results"] = bearish_scored
                    _persist_dashboard_state()

                    st.success(
                        f"✅ Selected {len(bullish_scored)} bullish and {len(bearish_scored)} bearish candidates from {len(syms)} symbols."
                    )
                    bull_tab, bear_tab = st.tabs(["🟢 Top 10 Bullish", "🔴 Top 10 Bearish"])
                    with bull_tab:
                        if bullish_scored:
                            _render_quick_score_results(
                                bullish_scored,
                                title="🟢 Top 10 Bullish Swing Candidates",
                                direction="bullish",
                                limit=10,
                            )
                        else:
                            st.warning("No bullish candidates passed scoring/quality filters.")
                    with bear_tab:
                        if bearish_scored:
                            _render_quick_score_results(
                                bearish_scored,
                                title="🔴 Top 10 Bearish Swing Candidates",
                                direction="bearish",
                                limit=10,
                            )
                        else:
                            st.warning("No bearish candidates passed scoring/quality filters.")

                else:
                    st.warning(f"❌ No stocks were successfully scored from {len(syms)} symbol(s).")
                    st.markdown("""
**Possible reasons:**
- Symbols may be invalid or delisted
- Data source unavailable (network issue)
- Try with a smaller list (5-10 symbols) to test
- Check symbols are valid NSE symbols (e.g., TCS, INFY, HDFCBANK)
                    """)

    elif st.session_state.get("qs_bullish_results") or st.session_state.get("qs_bearish_results") or st.session_state.get("qs_results"):
        bullish_cached = st.session_state.get("qs_bullish_results") or st.session_state.get("qs_results") or []
        bearish_cached = st.session_state.get("qs_bearish_results") or []
        bull_tab, bear_tab = st.tabs(["🟢 Top 10 Bullish", "🔴 Top 10 Bearish"])
        with bull_tab:
            _render_quick_score_results(
                bullish_cached,
                restored=True,
                title="🟢 Top 10 Bullish Swing Candidates",
                direction="bullish",
                limit=10,
            )
        with bear_tab:
            if bearish_cached:
                _render_quick_score_results(
                    bearish_cached,
                    restored=True,
                    title="🔴 Top 10 Bearish Swing Candidates",
                    direction="bearish",
                    limit=10,
                )
            else:
                st.info("Run Quick Score again to generate bearish rankings for this saved input.")

    # Show note if no data sources
    if not qs_sources:
        st.info(
            "💡 **No data sources loaded yet.** Go to the **📡 Links** tab to add your Chartink scanners, "
            "or use the sidebar to fetch symbols from a URL or API clause."
        )

    # Instructions
    with st.expander("💡 How to use Quick Score"):
        st.markdown("""
**Quick Score** ranks a pasted/source list into the best swing candidates on both sides:

### Method 1: Use Data Sources (Fast!) ⚡
1. **See data source cards at the top** with your loaded scanners
2. **View each source's symbols separately**; click **"📋 Use these N"** to replace the current input (not combine sources)
3. **Click "🎯 Score Now"** to instantly score all of them
4. Review **Top 10 Bullish** and **Top 10 Bearish** tabs

### Method 2: Manual Input
1. **Paste symbols** — comma-separated NSE stock symbols
2. **Click Score Now** — the agent scores bullish and bearish setups in parallel
3. **Review confidence** — 🟢 HIGH (80+), 🟡 MEDIUM (60-79), 🔴 LOW (<60)
4. **Check details** — expand each stock to see why it scored bullish/bearish
5. **Export or add** — save results or copy top bullish picks to your Watchlist

### Results Explained

**Confidence ratings:**
- 🟢 **HIGH (80+)** → Strong technical + fundamental setup, ready to trade
- 🟡 **MEDIUM (60-79)** → Good setup but with minor cautions
- 🔴 **LOW (<60)** → Weak setup, skip or reduce size

**What you get per stock:**
- **Score 0–100** — bullish long score or bearish short-side score
- **Entry/Stop/Target** — ATR-based risk levels. Bearish candidates use stop above entry and target below entry
- **Confidence rating** — probability the stock will perform well
- **Scoring breakdown** — exact rules that triggered for/against it
- **Sector & fundamentals** — market cap, PE, ROE, debt (when available)

### Best Practices ✅

**Quick Score vs Full Scan:**
- Quick Score = Fast feedback on specific stocks (1–50 symbols)
- Full Scan = Discover new ideas from a scanner (500+ symbols)

**Verify your picks** — paste Telegram tips and see if they match the agent's criteria

**Batch scoring** — paste 20–30 symbols and rank them in seconds

**Data sources** — use the "Use these" buttons to instantly score your saved scanners

### Tip: Set Up Data Sources

First time here? Go to the **📡 Links** tab and add your Chartink scanners. Then come back to Quick Score and click "Use these" to score them instantly!
        """)
