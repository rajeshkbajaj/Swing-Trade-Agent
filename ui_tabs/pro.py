"""Pro Scan section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import config
import sector_lookup
import streamlit as st
from swing_scorer import StockScore
from swing_scorer import enrich_fundamentals

def render(*, _apply_sector_rs_boost, _apply_sector_tailwind, _chartink_api_union, _persist_dashboard_state, _render_source_block, _score_all, max_per_sector, section, top_n) -> None:
    section("Pro Scan \u00b7 regime + earnings filters")

    # --- Live regime banner ---
    try:
        import regime as _regime_mod
        _reg = _regime_mod.current_regime()
    except Exception as _e:
        _reg = None
        st.warning(f"Regime check failed: {_e}")

    if _reg is not None:
        _colours = {"RISK_ON": ("#0f9d58", "\U0001F7E2"),
                    "NEUTRAL": ("#f4b400", "\U0001F7E1"),
                    "RISK_OFF": ("#db4437", "\U0001F534")}
        _hex, _dot = _colours.get(_reg.state, ("#666", "\u26AA"))
        st.markdown(
            f"<div style='padding:10px 14px;border-radius:8px;"
            f"background:{_hex}22;border-left:4px solid {_hex};'>"
            f"<b>{_dot} Market regime: {_reg.state}</b> "
            f"&mdash; size\u00d7{_reg.size_mult:g}, score penalty &minus;{_reg.score_penalty}"
            f"<br><span style='opacity:0.75;font-size:0.9em'>{_reg.reason}</span></div>",
            unsafe_allow_html=True,
        )

    st.write("")
    c1, c2, c3 = st.columns([1, 1, 1])
    apply_regime = c1.toggle("Apply regime filter", value=True,
                             help="Skip new longs in RISK_OFF; penalise score in NEUTRAL.")
    apply_earnings = c2.toggle("Apply earnings blackout", value=True,
                               help=f"Skip stocks with earnings inside "
                                    f"{getattr(config, 'EARNINGS_BLACKOUT_DAYS', 3)} days.")
    override = c3.toggle("Override RISK_OFF", value=False,
                         help="Ignore RISK_OFF and score anyway (still applies penalty).")

    # Loud warnings when safeguards are disabled. These are the two safeguards
    # that historically cost the most edge when turned off, so surface it before
    # the user runs a scan without them.
    if not apply_regime:
        st.warning(
            "\u26A0\uFE0F **Regime filter is OFF.** New longs will be taken even "
            "when NIFTY is below its 200-EMA and VIX is elevated \u2014 the "
            "single biggest source of drawdown for rules-based swing systems. "
            "Turn it back on unless you're intentionally overriding for a "
            "short-vol / mean-reversion play."
        )
    if not apply_earnings:
        st.warning(
            "\u26A0\uFE0F **Earnings blackout is OFF.** Trades entered within "
            f"{getattr(config, 'EARNINGS_BLACKOUT_DAYS', 3)} days of a print "
            "can gap through your ATR stop \u2014 the ATR-based risk model "
            "does not price event risk. Keep this on for defensive swings."
        )

    # ML meta-filter toggle. Loads the trained model on demand; if none is
    # trained yet we hide the option behind a caption.
    try:
        import meta_labeler as _ml_mod_pro
        _pro_bundle = _ml_mod_pro.load_model()
    except Exception:
        _pro_bundle = None

    if _pro_bundle is None:
        apply_ml_filter = False
        st.caption("\U0001F916 No ML model trained yet. Go to the "
                   "**ML Filter** tab to train one, then reload this tab to enable it.")
    else:
        _m = _pro_bundle.get("metrics", {})
        apply_ml_filter = st.toggle(
            f"\U0001F916 Apply ML meta-filter  \u00b7  AUC={_m.get('auc', '?')}  "
            f"\u00b7 threshold={_pro_bundle.get('threshold', 0.55)}",
            value=True, key="pro_apply_ml",
            help="Only keep signals whose meta-labeler P(win) is above the threshold.",
        )

    _pro_sources: dict[str, list[str]] = {}
    if st.session_state.get("nifty50_symbols"):
        _pro_sources["nifty50"] = st.session_state["nifty50_symbols"]
    if st.session_state.get("chartink_url_symbols"):
        _pro_sources["chartink_url"] = st.session_state["chartink_url_symbols"]
    api_union = _chartink_api_union()
    if api_union:
        _pro_sources["api_clause"] = api_union
    _pro_source_titles = {
        "nifty50": "🏦 Nifty 50 only",
        "chartink_url": "\U0001F310 Chartink URL (live)",
        "api_clause": "\U0001F4E1 Broad API clause",
    }
    # Merge saved multi-links (Links tab) that have fetched symbols.
    for _ln in st.session_state.get("chartink_links", []):
        _nm = _ln.get("name")
        _syms = st.session_state.get("chartink_link_symbols", {}).get(_nm)
        if _nm and _syms:
            _key = f"link:{_nm}"
            _pro_sources[_key] = _syms
            _pro_source_titles[_key] = f"\U0001F4E1 {_nm}"
    _total_pro = sum(len(v) for v in _pro_sources.values())

    if not _pro_sources:
        st.info("No symbols yet. Fetch a list from the sidebar first.")
    else:
        st.markdown(
            f'<span class="pill pill-blue">{len(_pro_sources)} source(s)</span>'
            f'<span class="pill pill-green">{_total_pro} symbols</span>'
            f'<span class="pill pill-amber">Top {int(top_n)}</span>',
            unsafe_allow_html=True,
        )

        # Warn but don't disable: user may still want to see the ranked list.
        risk_off = (_reg is not None and _reg.state == "RISK_OFF"
                    and apply_regime and not override)
        if risk_off:
            st.warning(
                "Market is **RISK_OFF** and regime filter is on. New longs will "
                "be skipped and step 3 will be empty. Toggle **Override RISK_OFF** "
                "to score anyway, or turn off the regime filter."
            )

        run_pro = st.button(
            f"\u25B6\ufe0f  Run pro scan on {_total_pro} stocks",
            type="primary", use_container_width=True, key="pro_run",
        )

        # Allow the Links tab to trigger this scan automatically (fetch-all +
        # run, or per-link "Fetch + Pro"). The flags are consumed once so they
        # don't loop. `_auto_run_pro_only` optionally narrows the scan to a
        # single source key (e.g. "link:VCP breakout").
        _auto_pro = st.session_state.pop("_auto_run_pro", False)
        _auto_pro_only = st.session_state.pop("_auto_run_pro_only", None)
        if _auto_pro and _auto_pro_only:
            _scoped = {k: v for k, v in _pro_sources.items() if k == _auto_pro_only}
            if _scoped:
                _pro_sources = _scoped
                _total_pro = sum(len(v) for v in _pro_sources.values())
                st.info(f"\U0001F517 Auto-running Pro Scan on **{_auto_pro_only}** only\u2026")
            else:
                st.warning(f"Requested source '{_auto_pro_only}' has no symbols; "
                           "running Pro Scan on all sources instead.")
                _auto_pro_only = None
        if _auto_pro and not _auto_pro_only:
            st.info("\U0001F517 Auto-running Pro Scan on freshly fetched links\u2026")

        if run_pro or _auto_pro:
            effective_regime = apply_regime and not override
            new_scored: dict[str, list[StockScore]] = {}
            for src_key, syms in _pro_sources.items():
                with st.spinner(f"[{_pro_source_titles[src_key]}] pro-scoring {len(syms)} stocks\u2026"):
                    new_scored[src_key] = _score_all(
                        syms, config.MAX_WORKERS, src_key,
                        apply_regime=effective_regime,
                        apply_earnings_blackout=apply_earnings,
                        ml_bundle=(_pro_bundle if apply_ml_filter else None),
                    )
            st.session_state["pro_scored_by_source"] = new_scored

            # Canonicalize duplicates across sources so sector-RS boost and any
            # future ML annotation propagate to every source column (see Scan
            # tab for the full rationale).
            canonical_pro: dict[str, StockScore] = {}
            for src_key in new_scored:
                rebuilt: list[StockScore] = []
                for s in new_scored[src_key]:
                    rebuilt.append(canonical_pro.setdefault(s.symbol, s))
                new_scored[src_key] = rebuilt
            merged: list[StockScore] = list(canonical_pro.values())
            merged.sort(key=lambda r: r.score, reverse=True)
            st.session_state["pro_scored"] = merged

            with st.spinner("Tagging sectors\u2026"):
                try:
                    pro_sectors_map = sector_lookup.get_sectors(
                        [s.symbol for s in merged]
                    )
                    st.session_state["pro_sectors"] = pro_sectors_map
                except Exception:
                    pro_sectors_map = {}
                    st.session_state["pro_sectors"] = {}

            # Sector-RS boost (see helper). Same rule as the Scan tab so the
            # two flows produce comparable numbers.
            try:
                _apply_sector_rs_boost(merged, pro_sectors_map)
                _apply_sector_tailwind(merged, pro_sectors_map)
                merged.sort(key=lambda r: r.score, reverse=True)
                for src_key in new_scored:
                    new_scored[src_key].sort(key=lambda r: r.score, reverse=True)
                st.session_state["pro_scored_by_source"] = new_scored
                st.session_state["pro_scored"] = merged
            except Exception:
                pass

            kept = sum(len(v) for v in new_scored.values())
            dropped = _total_pro - kept

            # Enrich fundamentals only for the ranked picks (see Scan tab).
            try:
                n_top = int(top_n)
                enrich_pool: list[StockScore] = []
                _seen_fx: set[str] = set()
                for _src_list in new_scored.values():
                    for _s in _src_list[: max(n_top * 2, 20)]:
                        if _s.symbol not in _seen_fx:
                            _seen_fx.add(_s.symbol)
                            enrich_pool.append(_s)
                if enrich_pool:
                    with st.spinner(
                        f"Enriching fundamentals for {len(enrich_pool)} "
                        f"ranked picks\u2026"
                    ):
                        enrich_fundamentals(enrich_pool)
                    for src_key in new_scored:
                        new_scored[src_key].sort(key=lambda r: r.score, reverse=True)
                    merged.sort(key=lambda r: r.score, reverse=True)
                    st.session_state["pro_scored_by_source"] = new_scored
                    st.session_state["pro_scored"] = merged
            except Exception:
                pass

            _persist_dashboard_state()
            st.success(f"\u2705 Pro scan: kept {kept}, filtered {dropped}.")

        # --- Step 3: pro ranked picks ---
        st.write("")
        section("Ranked picks (pro-filtered)")
        pro_scored = st.session_state.get("pro_scored_by_source", {})
        if pro_scored:
            n = int(top_n)
            sec_map = st.session_state.get("pro_sectors", {})
            for src_key, scored in pro_scored.items():
                _render_source_block(
                    _pro_source_titles.get(src_key, src_key), scored, n,
                    f"pro_{src_key}", sectors=sec_map,
                    max_per_sector=int(max_per_sector),
                )
        else:
            st.caption("Run the pro scan to see filtered Top-N picks here.")
