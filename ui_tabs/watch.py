"""Watchlist section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import pandas as pd
import streamlit as st
import watchlist as watchlist_mod
from datetime import datetime

def render(*, section) -> None:
    section("\U0001F4CB Watchlist \u00b7 entry tracker")
    st.caption(
        "Track stocks you've analysed and get a clear **ENTRY NOW** flag when the "
        "live price reaches your chosen entry zone. Add stocks from the Scan tab "
        "(Step 4) or below. Prices are the latest daily close (click Refresh)."
    )

    _wl_items = watchlist_mod.load()

    _wtop1, _wtop2, _wtop3 = st.columns([1, 1, 2])
    with _wtop1:
        _wl_refresh = st.button("\U0001F504 Refresh prices", key="wl_refresh",
                                use_container_width=True, type="primary")
    with _wtop2:
        _wl_clear = st.button("\U0001F5D1\ufe0f Clear all", key="wl_clear",
                              use_container_width=True)
    if _wl_clear:
        watchlist_mod.clear()
        st.session_state.pop("wl_price_map", None)
        st.rerun()

    if _wl_refresh:
        with st.spinner("Fetching live prices\u2026"):
            _pm = watchlist_mod.live_prices(watchlist_mod.symbols())
            st.session_state["wl_price_map"] = _pm
            st.session_state["wl_price_ts"] = datetime.now().strftime("%Y-%m-%d %H:%M")

    _price_map = st.session_state.get("wl_price_map", {})
    _price_ts = st.session_state.get("wl_price_ts")

    if not _wl_items:
        st.info(
            "Your watchlist is empty. Go to the **\U0001F50E Scan** tab, run analysis, "
            "then use **Step 4 \u00b7 Track an entry** to add stocks here. Or add one "
            "manually below."
        )
    else:
        if _price_ts:
            st.caption(f"Live prices as of **{_price_ts}** (daily close). "
                       "Click **Refresh prices** to update.")
        else:
            st.caption("Click **\U0001F504 Refresh prices** to pull live prices and "
                       "compute entry status.")

        _rows = watchlist_mod.evaluate(_price_map)
        _wdf = pd.DataFrame(_rows)

        # Actionable summary.
        _n_now = sum(1 for r in _rows if r["Status"] == "ENTRY NOW")
        _n_near = sum(1 for r in _rows if r["Status"] == "Near entry")
        if _n_now:
            st.success(f"\U0001F3AF **{_n_now}** stock(s) have reached their entry zone "
                       f"(**ENTRY NOW**). {_n_near} more are near entry.")
        elif _n_near:
            st.warning(f"\U0001F7E1 {_n_near} stock(s) are **near** their entry zone.")

        def _colour_status(v):
            s = str(v or "")
            if s == "ENTRY NOW":
                return "background-color:#1b5e20;color:white;font-weight:700;"
            if s == "Near entry":
                return "background-color:#fff9c4;color:#795548;font-weight:600;"
            if s == "Waiting":
                return "background-color:#eceff1;color:#455a64;"
            return "background-color:#ffcdd2;color:#b71c1c;"

        def _colour_dist(v):
            try:
                x = abs(float(v))
            except Exception:
                return ""
            if x <= 1:
                return "background-color:#c8e6c9;color:#1b5e20;font-weight:700;"
            if x <= 3:
                return "background-color:#dcedc8;color:#33691e;"
            if x <= 7:
                return "background-color:#fff9c4;color:#795548;"
            return ""

        _wl_fmt = {
            "Entry": "{:,.2f}", "Live": "{:,.2f}", "Stop": "{:,.2f}",
            "Target": "{:,.2f}", "Dist to Entry %": "{:+.1f}",
            "To Stop %": "{:+.1f}", "To Target %": "{:+.1f}", "Score": "{:.0f}",
        }
        _styled = _wdf.style.format(_wl_fmt, na_rep="\u2013")
        if "Status" in _wdf.columns:
            _styled = _styled.map(_colour_status, subset=["Status"])
        if "Dist to Entry %" in _wdf.columns:
            _styled = _styled.map(_colour_dist, subset=["Dist to Entry %"])
        st.dataframe(_styled, use_container_width=True, hide_index=True)

        st.download_button(
            "\u2B07\uFE0F Download watchlist CSV",
            _wdf.to_csv(index=False).encode("utf-8"),
            file_name=f"watchlist_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
            mime="text/csv", key="wl_dl",
        )

        # Remove a symbol.
        _rc1, _rc2 = st.columns([2, 1])
        with _rc1:
            _wl_rm = st.selectbox("Remove a stock", watchlist_mod.symbols(),
                                  key="wl_rm_sym")
        with _rc2:
            st.write("")
            st.write("")
            if st.button("\U0001F5D1\ufe0f Remove", key="wl_rm_go",
                         use_container_width=True):
                watchlist_mod.remove(_wl_rm)
                st.rerun()

    # Manual add (works even without a scan).
    with st.expander("\u2795 Add a stock manually", expanded=not _wl_items):
        _mc1, _mc2, _mc3, _mc4 = st.columns(4)
        with _mc1:
            _m_sym = st.text_input("Symbol", value="", key="wl_m_sym",
                                   placeholder="e.g. TCS").strip().upper()
        with _mc2:
            _m_entry = st.number_input("Entry \u20b9", min_value=0.0, value=0.0,
                                       step=0.5, key="wl_m_entry")
        with _mc3:
            _m_type = st.selectbox("Entry type", ["dip", "breakout"], key="wl_m_type")
        with _mc4:
            _m_tol = st.number_input("Near tol %", min_value=0.0, max_value=10.0,
                                     value=1.5, step=0.5, key="wl_m_tol")
        _mc5, _mc6, _mc7 = st.columns(3)
        with _mc5:
            _m_stop = st.number_input("Stop \u20b9", min_value=0.0, value=0.0,
                                      step=0.5, key="wl_m_stop")
        with _mc6:
            _m_tgt = st.number_input("Target \u20b9", min_value=0.0, value=0.0,
                                     step=0.5, key="wl_m_tgt")
        with _mc7:
            st.write("")
            st.write("")
            _m_go = st.button("\U0001F4CC Add", key="wl_m_go",
                              use_container_width=True, type="primary")
        _m_notes = st.text_input("Notes", value="", key="wl_m_notes")
        if _m_go:
            if _m_sym and _m_entry > 0:
                watchlist_mod.add_item(
                    _m_sym, _m_entry, entry_type=_m_type, tol_pct=_m_tol,
                    stop=_m_stop or None, target=_m_tgt or None, notes=_m_notes,
                )
                st.success(f"\u2705 Added {_m_sym}.")
                st.rerun()
            else:
                st.warning("Enter a symbol and a positive entry price.")

    with st.expander("How the entry tracker works"):
        st.markdown(
            "**Status** is computed from your entry type and the live price:\n"
            "- **dip** (buy the pullback): triggers **ENTRY NOW** when live price "
            "falls to \u2264 your entry.\n"
            "- **breakout** (buy the breakout): triggers **ENTRY NOW** when live "
            "price rises to \u2265 your entry.\n"
            "- **Near entry** = within your tolerance % of the trigger.\n\n"
            "**Dist to Entry %** = how far the price still has to move to trigger "
            "(green = very close). **To Stop % / To Target %** show room to your "
            "risk/reward levels from the live price.\n\n"
            "Prices are the latest **daily close** via Yahoo. Click **Refresh "
            "prices** during market hours for the freshest reading. Your watchlist "
            "is saved to disk, so it persists across app restarts."
        )
