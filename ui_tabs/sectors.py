"""Sectors section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import config
import pandas as pd
import sector_lookup
import sector_trends
import streamlit as st
from datetime import datetime
from fno_list import FNO_SYMBOLS
from instrument_filter import filter_equities
from swing_scorer import StockScore

def render(*, _available_symbol_sources, _score_all, _score_cols, _to_df, max_workers) -> None:
    st.subheader("\U0001F9ED Sector outlook \u2014 next week & next month")
    st.caption(
        "Which NSE sectors are turning **bullish** or **bearish**, ranked by a "
        "trend + momentum + relative-strength model on the sectoral indices. "
        "This is a *trend-continuation probability*, not a price prediction \u2014 "
        "**decision-support only, not financial advice.**"
    )

    c1, c2 = st.columns([1, 3])
    run_sec = c1.button("\U0001F504 Analyze sectors", key="sec_run",
                        use_container_width=True)
    if c2.button("\u267B\ufe0f Clear cache", key="sec_clear"):
        st.session_state.pop("sector_outlooks", None)
        st.session_state.pop("sector_outlooks_ts", None)

    st.checkbox(
        "\U0001F32C\ufe0f Apply sector tailwind to Scan / Pro Scan / All-in-One",
        key="use_sector_tailwind",
        help="Nudge each stock's score by its sector's monthly outlook: "
             "+4 if the sector is Bullish, -4 if Bearish (0 if Neutral). "
             "Uses the latest snapshot above \u2014 re-run analysis to refresh it.",
    )

    if run_sec:
        with st.spinner("Downloading sectoral indices & scoring\u2026"):
            try:
                outs = sector_trends.analyze_all()
            except Exception as e:
                outs = []
                st.error(f"Sector analysis failed: {e}")
        if outs:
            st.session_state["sector_outlooks"] = outs
            st.session_state["sector_outlooks_ts"] = datetime.now()
            sector_trends.save_state(outs)   # persist across app restarts
            # Optional: track for accuracy scorecard (safe fallback if module is stale).
            if hasattr(sector_trends, "save_history_run"):
                sector_trends.save_history_run(outs)
        else:
            st.error("No sector data came back (network / yfinance hiccup). "
                     "Please click **\U0001F504 Analyze sectors** again.")

    def _is_complete(_outs) -> bool:
        """True only if every outlook carries all the current horizons."""
        if not _outs:
            return False
        exp = getattr(sector_trends, "EXPECTED_HORIZONS",
                      ("today", "week", "nextweek", "month"))
        return all(all(h in (getattr(o, "horizons", {}) or {}) for h in exp)
                   for o in _outs)

    # Prefer the in-session snapshot, but drop it if it's stale (missing a newer
    # horizon like Today / Next week) so we never render half-empty tabs.
    outs = st.session_state.get("sector_outlooks")
    if outs and not _is_complete(outs):
        outs = None
        st.session_state.pop("sector_outlooks", None)

    # Fall back to the last on-disk snapshot so the tab isn't empty after a
    # restart (load_state already rejects stale snapshots).
    if not outs:
        disk_outs, disk_ts = sector_trends.load_state()
        if disk_outs:
            outs = disk_outs
            st.session_state["sector_outlooks"] = disk_outs
            if disk_ts:
                st.session_state["sector_outlooks_ts"] = disk_ts

    if not outs:
        st.info("Click **\U0001F504 Analyze sectors** to pull the latest sectoral "
                "index data and rank bullish / bearish sectors.")
    else:
        ts = st.session_state.get("sector_outlooks_ts")
        if ts:
            ts_str = ts.strftime("%Y-%m-%d %H:%M:%S") if hasattr(ts, "strftime") \
                else str(ts).replace("T", " ")
            st.caption(f"Last updated: {ts_str} \u00b7 {len(outs)} sectors")

        # ---- Market breadth banner (month horizon) ----
        if hasattr(sector_trends, "breadth"):
            _br = sector_trends.breadth(outs, "month")
            st.markdown(f"**Market bias (month):** {_br['bias']}")
            bcol1, bcol2, bcol3, bcol4 = st.columns(4)
            bcol1.metric("\U0001F7E2 Bullish", _br["bull"])
            bcol2.metric("\U0001F7E1 Neutral", _br["neutral"])
            bcol3.metric("\U0001F534 Bearish", _br["bear"])
            bcol4.metric("% Bullish", f"{_br['pct_bull']:.0f}%")

        # ---- Prime sectors to fish for stocks in ----
        if hasattr(sector_trends, "prime_sectors"):
            _prime = sector_trends.prime_sectors(outs, top_k=5)
            with st.container(border=True):
                st.markdown("#### \u2B50 Prime sectors to trade "
                            "(multi-horizon agreement + momentum + volume)")
                if _prime is not None and not _prime.empty:
                    st.caption("Go long **stocks inside these sectors** \u2014 use the "
                               "Scan tab\u2019s \u201c\U0001F32C\ufe0f Only bullish-sector "
                               "stocks\u201d filter to shortlist them.")
                    _psty = _prime.style
                    if "Month score" in _prime.columns:
                        _psty = _psty.format({"Month score": "{:.0f}",
                                              "Prime score": "{:.1f}"})
                    st.dataframe(_psty, use_container_width=True, hide_index=True)
                else:
                    st.info("No sector is broadly bullish right now \u2014 stand aside "
                            "or trade very selectively.")

        # ---- Download current outlook ----
        try:
            _dl = pd.concat(
                [sector_trends.to_frame(outs, h).assign(Horizon=h)
                 for h in ("today", "week", "nextweek", "month")],
                ignore_index=True)
            st.download_button(
                "\u2B07\ufe0f Download outlook (CSV)", _dl.to_csv(index=False),
                file_name="sector_outlook.csv", mime="text/csv",
                key="sec_dl_csv")
        except Exception:
            pass

        # ---- Heatmap, Divergence, Accuracy ----
        st.write("")
        hm_col, div_col, acc_col = st.columns(3)

        # Heatmap view (Month horizon) — safe fallback for stale module
        with hm_col:
            with st.expander("\U0001F9EA Heatmap (month outlook)"):
                if hasattr(sector_trends, "heatmap_frame"):
                    heat_df = sector_trends.heatmap_frame(outs, "month")
                    if not heat_df.empty:
                        st.dataframe(heat_df, use_container_width=True, hide_index=True)
                    else:
                        st.info("No data.")
                else:
                    st.info("(Restart Streamlit to enable heatmap.)")

        # Divergence alerts (Today vs Month mismatch) — safe fallback
        with div_col:
            with st.expander("\u26A0\ufe0f Divergence alerts"):
                if hasattr(sector_trends, "get_divergence"):
                    divs = [sector_trends.get_divergence(o) for o in outs]
                    divs = [d for d in divs if d]
                    if divs:
                        for d in divs:
                            st.warning(d)
                    else:
                        st.success("No divergences (outlooks aligned).")
                else:
                    st.info("(Restart Streamlit to enable divergence alerts.)")

        # Historical accuracy (backtest sector calls) — safe fallback
        with acc_col:
            with st.expander("\U0001F4CA Accuracy (last 10 runs)"):
                if hasattr(sector_trends, "accuracy_scorecard"):
                    acc_df = sector_trends.accuracy_scorecard(outs)
                    if acc_df is not None:
                        st.dataframe(acc_df, use_container_width=True)
                    else:
                        st.info("Insufficient history (<2 runs).")
                else:
                    st.info("(Restart Streamlit to enable accuracy scorecard.)")

        st.write("")

        def _render_horizon(horizon: str, title: str) -> None:
            df = sector_trends.to_frame(outs, horizon)
            if df.empty:
                st.warning("No sector data available.")
                return
            st.markdown(f"#### {title}")

            # Add momentum + volume as SEPARATE columns (keep Bull score numeric
            # so coloring/formatting works and we don't corrupt the float dtype).
            if hasattr(sector_trends, "momentum_arrow"):
                mom_by_name = {}
                vol_by_name = {}
                for o in outs:
                    mom_d = o.momentum_delta.get(horizon) if o.momentum_delta else None
                    mom_by_name[o.name] = sector_trends.momentum_arrow(mom_d)
                    vol_by_name[o.name] = (f"{o.volume_ratio:.1f}x"
                                           if o.volume_ratio else "\u2014")
                df["Mom"] = df["Sector"].map(mom_by_name).fillna("\u2014")
                df["Vol"] = df["Sector"].map(vol_by_name).fillna("\u2014")

            bulls = df[df["Outlook"].str.contains("Bullish")]["Sector"].tolist()
            bears = df[df["Outlook"].str.contains("Bearish")]["Sector"].tolist()
            m1, m2 = st.columns(2)
            m1.success("**\U0001F7E2 Leaders:** " +
                       (", ".join(bulls) if bulls else "\u2014"))
            m2.error("**\U0001F534 Laggards:** " +
                     (", ".join(bears) if bears else "\u2014"))

            # Color the Bull-score cell red->amber->green WITHOUT matplotlib
            # (background_gradient needs matplotlib; this is dependency-free).
            def _score_bg(v):
                if v is None or pd.isna(v):
                    return ""
                try:
                    score = float(v)
                except (ValueError, TypeError):
                    return ""
                t = max(0.0, min(1.0, score / 100.0))
                if t < 0.5:                       # red -> amber
                    r, g = 220, int(60 + (200 - 60) * (t / 0.5))
                    b = 60
                else:                             # amber -> green
                    r = int(220 - (220 - 40) * ((t - 0.5) / 0.5))
                    g, b = 200, 60
                return f"background-color: rgba({r},{g},{b},0.35)"

            sty = df.style
            if "Bull score" in df.columns:
                sty = sty.map(_score_bg, subset=["Bull score"])
            fmt = {}
            for col in ("Bull score", "Exp. move %", "Momentum % (lookback)",
                        "RS vs NIFTY %", "RSI"):
                if col in df.columns:
                    fmt[col] = "{:.1f}"
            st.dataframe(sty.format(fmt, na_rep="\u2014"),
                        use_container_width=True, hide_index=True)

        tw_today, tw_week, tw_next, tw_month = st.tabs(
            ["\u26A1 Today (~1d)", "\U0001F5D3\ufe0f This week (~5d)",
             "\U0001F4C5 Next week (~10d)", "\U0001F4C6 Next month (~21d)"])
        with tw_today:
            _render_horizon("today", "Outlook for the next trading session")
        with tw_week:
            _render_horizon("week", "Outlook for this week (~5 trading days)")
        with tw_next:
            _render_horizon("nextweek", "Outlook by end of next week (~10 trading days)")
        with tw_month:
            _render_horizon("month", "Outlook for the next ~21 trading days")

        # ---- Top stocks inside the trending (bullish) sectors ----
        with st.container(border=True):
            st.markdown("#### \U0001F525 Top 5 stocks in trending sectors")
            # Prefer the ranked Prime-sectors list; fall back to month-bullish
            # sectors straight from the snapshot so this works even if the
            # running sector_trends module predates prime_sectors().
            _prime_names: list[str] = []
            if ("_prime" in dir() and _prime is not None
                    and not _prime.empty):
                _prime_names = list(_prime["Sector"])
            else:
                _rank = []
                for _o in outs:
                    _h = _o.horizons.get("month", {})
                    if "Bullish" in (_h.get("label") or ""):
                        _rank.append((_o.name, _h.get("score") or 0))
                _rank.sort(key=lambda t: t[1], reverse=True)
                _prime_names = [n for n, _ in _rank[:5]]
            if not _prime_names:
                st.info("No broadly-bullish sectors right now \u2014 nothing to fish in.")
            else:
                st.caption("Ranked by score within each trending sector. "
                           "Choose where to pull candidates from, then score.")
                # Reuse anything already scored this session (instant), keyed by symbol.
                _pool: dict[str, StockScore] = {}
                for _bag in ("scored_by_source", "pro_scored_by_source"):
                    for _lst in (st.session_state.get(_bag) or {}).values():
                        for _s in _lst:
                            _pool[_s.symbol] = _s

                _src_map = _available_symbol_sources()
                cc0, cc1, cc2 = st.columns([2, 1, 2])
                _src_choice = cc0.selectbox(
                    "Stock source", list(_src_map.keys()),
                    key="sec_fish_src",
                    help="Pull sector constituents from the F&O universe, a "
                         "Chartink scanner, the Broad API list, a saved Link, "
                         "or the union of everything you've fetched.")
                _fno_only = cc1.checkbox("F&O only", value=True,
                                         key="sec_fish_fno",
                                         help="Keep only F&O-eligible names "
                                              "from the chosen source.")
                _do = cc2.button("\U0001F50E Score constituents", key="sec_fish_btn",
                                 use_container_width=True,
                                 help="Download + score the stocks in the "
                                      "trending sectors from the chosen source.")
                _grouped = st.session_state.get("sector_top_stocks") or {}

                if _do:
                    _entry = _src_map.get(_src_choice, {})
                    _universe = list(_entry.get("symbols") or [])
                    _src_url = _entry.get("url")
                    _src_name = _entry.get("name")
                    # Auto-fetch a saved link the first time it's chosen.
                    if not _universe and _src_url:
                        with st.spinner(f"Fetching {_src_choice}\u2026"):
                            try:
                                from chartink_extractor import (
                                    fetch_symbols_from_chartink_url as _fx)
                                _universe = _fx(_src_url, headless=True,
                                                timeout_ms=60000)
                                if config.EXCLUDE_NON_EQUITY:
                                    _universe = filter_equities(_universe)
                                if _src_name:
                                    st.session_state.setdefault(
                                        "chartink_link_symbols", {})[_src_name] = _universe
                            except Exception as _e:
                                st.error(f"Fetch failed for {_src_choice}: {_e}")
                                _universe = []
                    if _fno_only:
                        _universe = [s for s in _universe if s in FNO_SYMBOLS]
                    # Resolve sectors for the whole chosen universe (cache-backed,
                    # so Chartink/API names get tagged too), then keep only those
                    # mapping to a trending NSE index.
                    with st.spinner("Resolving sectors\u2026"):
                        try:
                            _secmap = sector_lookup.get_sectors(_universe)
                        except Exception:
                            _secmap = {}
                    _grouped_syms = {n: [] for n in _prime_names}
                    for _sym in _universe:
                        _g = _secmap.get(_sym)
                        _idx = sector_trends.SECTOR_YF_MAP.get(_g) if _g else None
                        if _idx in _grouped_syms:
                            _grouped_syms[_idx].append(_sym)
                    _need = sorted({s for lst in _grouped_syms.values() for s in lst})
                    if not _need:
                        st.warning(
                            f"No stocks from **{_src_choice}** map to the "
                            "trending sectors. Try another source, uncheck "
                            "**F&O only**, or fetch a scanner in the Links tab.")
                    else:
                        # Score only symbols not already in the session pool.
                        _missing = [s for s in _need if s not in _pool]
                        if _missing:
                            _fresh = _score_all(_missing, int(max_workers),
                                                label="Sector constituents")
                            for _s in _fresh:
                                _pool[_s.symbol] = _s
                        _grouped = {n: [] for n in _prime_names}
                        for _sym in _need:
                            _sc = _pool.get(_sym)
                            if _sc is None:
                                continue
                            _g = getattr(_sc, "sector", None) or _secmap.get(_sym)
                            _idx = sector_trends.SECTOR_YF_MAP.get(_g) if _g else None
                            if _idx in _grouped:
                                if not getattr(_sc, "sector", None):
                                    _sc.sector = _g
                                _grouped[_idx].append(_sc)
                        for _idx in _grouped:
                            _grouped[_idx].sort(key=lambda r: r.score, reverse=True)
                        st.session_state["sector_top_stocks"] = _grouped

                if any(_grouped.get(n) for n in _prime_names):
                    _sec_map_now = st.session_state.get("sectors", {})
                    for _idx in _prime_names:
                        _lst = (_grouped.get(_idx) or [])[:5]
                        if not _lst:
                            continue
                        st.markdown(f"**{_idx}** \u2014 top {len(_lst)}")
                        _df5 = _to_df(_lst, _sec_map_now)
                        _cols = [c for c in ("Signal", "Symbol", "Chart", "Score",
                                             "Sector", "Price", "Stop Loss",
                                             "Target", "R:R", "Qty")
                                 if c in _df5.columns]
                        st.dataframe(_df5[_cols], use_container_width=True,
                                     hide_index=True, column_config=_score_cols())
                else:
                    st.caption("\U0001F449 Click **\U0001F50E Score constituents** to "
                               "list the strongest stocks inside the trending sectors.")

        with st.expander("\u2139\ufe0f How the bull score is built"):
            st.markdown(
                "- **Trend structure (30%)** \u2014 price vs EMA20 / EMA50 / EMA200 "
                "stacking.\n"
                "- **Momentum (25%)** \u2014 rate-of-change over a horizon-scaled "
                "lookback (~10d today, ~15d this week, ~30d next week, ~63d month).\n"
                "- **Relative strength vs NIFTY (30%)** \u2014 is the sector leading "
                "or lagging the broad market?\n"
                "- **RSI positioning (15%)** \u2014 momentum state.\n\n"
                "**Horizons:** \u26A1 Today (~1d) \u00b7 \U0001F5D3\ufe0f This week (~5d) \u00b7 "
                "\U0001F4C5 Next week (~10d) \u00b7 \U0001F4C6 Next month (~21d). "
                "The score/label use the SAME trend+momentum+RS blend; only the "
                "lookback and projection length change per horizon.\n\n"
                "**Bull score \u2265 60 \u2192 Bullish, \u2264 40 \u2192 Bearish, else Neutral.** "
                "*Exp. move %* projects the recent per-day drift across the horizon, "
                "tempered when trend and momentum disagree. Momentum persists over "
                "1 week\u20133 months on average \u2014 the **Today** view is inherently "
                "the noisiest, so treat it as a bias, not a call. Size responsibly.\n\n"
                "\U0001F32A\ufe0f **India-VIX dampening:** when implied vol is elevated "
                "(VIX > 17) every bull score is pulled toward neutral (up to 50% at "
                "VIX \u2265 22), because momentum-continuation is less reliable in a "
                "high-volatility tape."
            )
