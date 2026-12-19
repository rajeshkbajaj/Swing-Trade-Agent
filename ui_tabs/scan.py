"""Scan section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import config
import json
import pandas as pd
import sector_lookup
import streamlit as st
import watchlist as watchlist_mod
from fno_list import FNO_SYMBOLS
from swing_scorer import StockScore
from swing_scorer import enrich_fundamentals

def render(*, _annotate_ml_probs, _apply_sector_rs_boost, _apply_sector_tailwind, _chartink_api_union, _render_llm_ranked, _render_source_block, _run_llm_rerank, _score_all, _score_hist, _show_scores, _to_df, max_per_sector, section, top_n) -> None:
    sources: dict[str, list[str]] = {}
    if st.session_state.get("chartink_url_symbols"):
        sources["chartink_url"] = st.session_state["chartink_url_symbols"]
    api_union = _chartink_api_union()
    if api_union:
        sources["api_clause"] = api_union

    source_titles = {
        "chartink_url": "\U0001F310 Chartink URL (live)",
        "api_clause": "\U0001F4E1 Broad API clause",
    }

    # Merge in any saved multi-links that have been fetched (Links tab).
    for _ln in st.session_state.get("chartink_links", []):
        _nm = _ln.get("name")
        _syms = st.session_state.get("chartink_link_symbols", {}).get(_nm)
        if _nm and _syms:
            _key = f"link:{_nm}"
            sources[_key] = _syms
            source_titles[_key] = f"\U0001F4E1 {_nm}"
    scored_by_source: dict[str, list[StockScore]] = st.session_state.get("scored_by_source", {})

    # --- Step 1: sources ---
    section("Step 1 \u00b7 Fetched stock lists")
    if not sources:
        st.info(
            "No symbols yet. Open the sidebar and use **Fetch from URL** "
            "and/or **Fetch broad list** to load stocks."
        )

    cols = st.columns(len(sources)) if sources else []
    for col, (src_key, syms) in zip(cols, sources.items()):
        with col:
            with st.container(border=True):
                st.markdown(f"**{source_titles[src_key]}**")
                in_fno = [s for s in syms if s in FNO_SYMBOLS]
                mc1, mc2 = st.columns(2)
                mc1.metric("Symbols", len(syms))
                mc2.metric("F&O", len(in_fno))

                src_scored = scored_by_source.get(src_key, [])
                if src_scored:
                    sectors_map = st.session_state.get("sectors", {})
                    df_full = _to_df(src_scored, sectors_map)
                    df_full.insert(0, "Rank", range(1, len(df_full) + 1))
                    df_full["F&O"] = ["\u2705" if s in FNO_SYMBOLS else "" for s in df_full["Symbol"]]
                    st.caption("Score distribution")
                    _score_hist(src_scored, key=src_key)
                    st.caption(
                        "Full analysis (sorted by score) \u00b7 "
                        "**Fund** column is blank for rows outside the ranked "
                        "Top-N \u2014 fundamentals are only fetched for the "
                        "picks that made the cut (fast-scan mode). To enrich "
                        "the full list, click **Enrich all** below."
                    )
                    _show_scores(df_full, height=300)
                    d0, d1, d2 = st.columns([1.2, 1, 1])
                    if d0.button(
                        "\U0001F9FE Enrich fundamentals for full list",
                        key=f"{src_key}_enrich_all", width="stretch",
                        help="Fetch Screener+yfinance fundamentals for every "
                             "row in this table. Slow -- only click if you "
                             "want the Fund column filled for all rows, not "
                             "just the Top-N picks."
                    ):
                        with st.spinner(
                            f"Enriching {len(src_scored)} rows\u2026"
                        ):
                            try:
                                enrich_fundamentals(src_scored)
                                st.session_state["scored_by_source"] = scored_by_source
                                st.rerun()
                            except Exception as _e:
                                st.error(f"Enrich failed: {_e}")
                    d1.download_button("\u2B07\ufe0f CSV", df_full.to_csv(index=False),
                                       file_name=f"{src_key}_full_analysis.csv", mime="text/csv",
                                       key=f"{src_key}_full_csv", width="stretch")
                    d2.download_button("\u2B07\ufe0f JSON", json.dumps([s.to_dict() for s in src_scored], indent=2),
                                       file_name=f"{src_key}_full_analysis.json", mime="application/json",
                                       key=f"{src_key}_full_json", width="stretch")
                else:
                    df_raw = pd.DataFrame({
                        "#": range(1, len(syms) + 1),
                        "Symbol": syms,
                        "F&O": ["\u2705" if s in FNO_SYMBOLS else "" for s in syms],
                    })
                    st.dataframe(df_raw, width="stretch", hide_index=True, height=300)
                    e1, e2 = st.columns(2)
                    e1.download_button("\u2B07\ufe0f CSV", df_raw.to_csv(index=False),
                                       file_name=f"{src_key}_symbols.csv", mime="text/csv",
                                       key=f"{src_key}_raw_csv", width="stretch")
                    e2.download_button("\u2B07\ufe0f TXT", "\n".join(syms),
                                       file_name=f"{src_key}_symbols.txt", mime="text/plain",
                                       key=f"{src_key}_raw_txt", width="stretch")

    # --- Step 2: run analysis ---
    st.write("")
    section("Step 2 \u00b7 Score & rank")
    total_syms = sum(len(v) for v in sources.values())
    if sources:
        st.markdown(
            f'<span class="pill pill-blue">{len(sources)} source(s)</span>'
            f'<span class="pill pill-green">{total_syms} symbols</span>'
            f'<span class="pill pill-amber">Top {int(top_n)}</span>',
            unsafe_allow_html=True,
        )
    run_btn = st.button(
        f"\u25B6\ufe0f  Run analysis on {total_syms} stocks",
        type="primary", disabled=not sources, use_container_width=True,
    )

    if run_btn:
        new_scored: dict[str, list[StockScore]] = {}
        for src_key, syms in sources.items():
            with st.spinner(f"[{source_titles[src_key]}] scoring {len(syms)} stocks\u2026"):
                new_scored[src_key] = _score_all(syms, config.MAX_WORKERS, src_key)
        st.session_state["scored_by_source"] = new_scored

        # Canonicalize: if the same symbol appears in multiple sources, every
        # per-source list must reference the SAME StockScore object -- otherwise
        # only the first source's copy will receive the sector tag, sector-RS
        # boost, and (later) ml_prob annotation. The other sources would then
        # render the pick without those enrichments (silently wrong UI).
        canonical: dict[str, StockScore] = {}
        for src_key in new_scored:
            rebuilt: list[StockScore] = []
            for s in new_scored[src_key]:
                rebuilt.append(canonical.setdefault(s.symbol, s))
            new_scored[src_key] = rebuilt
        merged: list[StockScore] = list(canonical.values())
        merged.sort(key=lambda r: r.score, reverse=True)
        st.session_state["scored"] = merged

        # Tag sectors for EVERY scored symbol (the disk cache holds ~900 NSE
        # names, so this is essentially a free dict lookup for known symbols;
        # only truly-new ones incur a yfinance call). Previously we limited to
        # the top 120, which left lower-ranked per-source picks with a blank
        # "Sector" column even when the cache had them.
        with st.spinner("Tagging sectors\u2026"):
            try:
                all_syms = [s.symbol for s in merged]
                sectors_map = sector_lookup.get_sectors(all_syms)
                st.session_state["sectors"] = sectors_map
                # Also stamp the sector onto each StockScore so downstream
                # consumers (LLM re-rank, RS boost, CSV export) don't need the
                # map.
                for _s in merged:
                    if not getattr(_s, "sector", None):
                        _s.sector = sectors_map.get(_s.symbol)
            except Exception:
                sectors_map = {}
                st.session_state["sectors"] = {}

        # ---- Sector-RS boost (Minervini): stocks in the top-3 sectors by
        # 63-day return get +5 to their score. Runs post-scoring so we do NOT
        # need a second pass through analyze() -- keep the flow single-shot.
        try:
            _apply_sector_rs_boost(merged, sectors_map)
            _apply_sector_tailwind(merged, sectors_map)
            merged.sort(key=lambda r: r.score, reverse=True)
            # Refresh the per-source lists so the boost is visible in the UI.
            for src_key in new_scored:
                new_scored[src_key].sort(key=lambda r: r.score, reverse=True)
        except Exception as _e:
            st.caption(f"[dim]Sector-RS boost skipped: {_e}[/]")

        # ---- Fundamentals enrichment for RANKED PICKS ONLY ----
        # Scoring skipped fundamentals to keep the scan fast (see
        # `_score_all(skip_fundamentals=True)`). Now hydrate the small union
        # of top picks across sources so the Step 3 tables show ROE / PE /
        # market-cap and the score reflects the fundamental blend.
        try:
            n_top = int(top_n)
            enrich_pool: list[StockScore] = []
            _seen_fx: set[str] = set()
            for _src_list in new_scored.values():
                # Take ~2x TopN per source to guard against fundamentals-
                # driven re-ordering pushing a strong pick out of the visible
                # Top-N. Still tiny compared to the full universe.
                for _s in _src_list[: max(n_top * 2, 20)]:
                    if _s.symbol not in _seen_fx:
                        _seen_fx.add(_s.symbol)
                        enrich_pool.append(_s)
            if enrich_pool:
                with st.spinner(
                    f"Enriching fundamentals for {len(enrich_pool)} ranked picks\u2026"
                ):
                    enriched = enrich_fundamentals(enrich_pool)
                # Re-sort so any fundamental blend shifts are reflected.
                for src_key in new_scored:
                    new_scored[src_key].sort(key=lambda r: r.score, reverse=True)
                merged.sort(key=lambda r: r.score, reverse=True)
                st.caption(f"\U0001F9FE Enriched fundamentals for **{enriched}** "
                           f"ranked picks (skipped for the remaining "
                           f"{len(merged) - enriched} to keep the scan fast).")
        except Exception as _e:
            st.caption(f"[dim]Fundamental enrichment skipped: {_e}[/]")

        st.success(f"\u2705 Scored {sum(len(v) for v in new_scored.values())} stocks across {len(new_scored)} source(s).")
        scored_by_source = new_scored

        # NOTE: The LLM (AI) re-rank is intentionally NOT run automatically here.
        # AI analysis is opt-in -- the user triggers it explicitly via the
        # "Run LLM re-rank" button in the Step 4 section below. This avoids
        # spending tokens/money on every scan.

    # --- Step 3: ranked picks ---
    st.write("")
    section("Step 3 \u00b7 Ranked picks")
    if scored_by_source:
        n = int(top_n)
        sectors_map = st.session_state.get("sectors", {})
        for src_key, scored in scored_by_source.items():
            _render_source_block(source_titles.get(src_key, src_key), scored, n, src_key,
                                 sectors=sectors_map, max_per_sector=int(max_per_sector))
    else:
        st.caption("Run the analysis to see ranked Top-N and F&O picks here.")

    # --- Step 4: add analysed stocks to the entry-tracker watchlist ---
    if scored_by_source:
        st.write("")
        section("Step 5 \u00b7 Track an entry (add to Watchlist)")
        # Build symbol -> StockScore map across all sources for prefill.
        _score_by_sym = {}
        for _lst in scored_by_source.values():
            for _s in _lst:
                _score_by_sym.setdefault(_s.symbol, _s)
        _wl_syms = sorted(_score_by_sym.keys())
        with st.expander("\u2795 Add a stock to your Watchlist / entry tracker", expanded=False):
            st.caption(
                "Pick a stock you analysed, set the price you want to enter at, and "
                "the Watchlist tab will tell you when the live price reaches that "
                "**entry zone** \u2014 so you don't have to watch charts all day."
            )
            _wc1, _wc2, _wc3 = st.columns([1.4, 1, 1])
            with _wc1:
                _wl_pick = st.selectbox("Stock", _wl_syms, key="wl_add_sym")
            _picked = _score_by_sym.get(_wl_pick)
            _cur_price = float(getattr(_picked, "price", 0) or 0) if _picked else 0.0
            _def_stop = float(getattr(_picked, "stop_loss", 0) or 0) if _picked else 0.0
            _def_tgt = float(getattr(_picked, "target", 0) or 0) if _picked else 0.0
            _def_score = float(getattr(_picked, "score", 0) or 0) if _picked else None
            with _wc2:
                _wl_type = st.selectbox(
                    "Entry type", ["dip", "breakout"], key="wl_add_type",
                    help="**dip** = buy when price falls to your entry (pullback). "
                         "**breakout** = buy when price rises to your entry (breakout).",
                )
            with _wc3:
                _wl_tol = st.number_input("Near-zone tol %", min_value=0.0, max_value=10.0,
                                          value=1.5, step=0.5, key="wl_add_tol",
                                          help="How close (%) counts as 'Near entry'.")
            _wc4, _wc5, _wc6, _wc7 = st.columns(4)
            with _wc4:
                _wl_entry = st.number_input("Entry price \u20b9", min_value=0.0,
                                            value=round(_cur_price, 2), step=0.5, key="wl_add_entry",
                                            help="Defaults to the analysed price; edit to your desired level.")
            with _wc5:
                _wl_stop = st.number_input("Stop \u20b9", min_value=0.0,
                                           value=round(_def_stop, 2), step=0.5, key="wl_add_stop")
            with _wc6:
                _wl_tgt = st.number_input("Target \u20b9", min_value=0.0,
                                          value=round(_def_tgt, 2), step=0.5, key="wl_add_tgt")
            with _wc7:
                st.write("")
                st.write("")
                _wl_go = st.button("\U0001F4CC Add to Watchlist", key="wl_add_go",
                                   use_container_width=True, type="primary")
            _wl_notes = st.text_input("Notes (setup / reason)", value="", key="wl_add_notes")
            if _wl_go and _wl_pick and _wl_entry > 0:
                watchlist_mod.add_item(
                    _wl_pick, _wl_entry, entry_type=_wl_type, tol_pct=_wl_tol,
                    stop=_wl_stop or None, target=_wl_tgt or None,
                    score=_def_score, notes=_wl_notes,
                )
                if _cur_price:
                    st.caption(f"Analysed price was \u20b9{_cur_price:,.2f}.")
                st.success(f"\u2705 Added **{_wl_pick}** to your Watchlist "
                           f"(entry \u20b9{_wl_entry:,.2f}, {_wl_type}). "
                           "Open the **\U0001F4CB Watchlist** tab to track it.")

    # --- Step 3b: ML meta-filter comparison ---
    # Only shown when a trained model exists on disk. Runs side-by-side so the
    # operator can see WHICH rule-approved picks the ML classifier vetoes and
    # why -- turns the abstract "meta-labeling" idea into a concrete diff.
    if scored_by_source:
        try:
            import meta_labeler as _ml_view
            _view_bundle = _ml_view.load_model()
        except Exception:
            _view_bundle = None

        if _view_bundle is not None:
            st.write("")
            section("Step 3b \u00b7 \U0001F916 ML meta-filter comparison")
            _mm = _view_bundle.get("metrics", {})
            _thr = float(_view_bundle.get("threshold", 0.55))
            show_ml_compare = st.toggle(
                f"\U0001F916 Show ML comparison  \u00b7  AUC={_mm.get('auc', '?')}  "
                f"\u00b7 threshold={_thr}",
                value=True, key="scan_show_ml_compare",
                help="Score each pick with the trained meta-labeler and show "
                     "which stocks would be vetoed.",
            )
            if show_ml_compare:
                # Cache annotation on the merged list so re-toggling is free.
                merged_scored = st.session_state.get("scored", []) or []
                needs_annotate = any(getattr(s, "ml_prob", None) is None
                                     for s in merged_scored)
                if needs_annotate:
                    with st.spinner("Scoring each pick with the ML model\u2026"):
                        _annotate_ml_probs(merged_scored, _view_bundle)
                        st.session_state["scored"] = merged_scored

                n = int(top_n)
                rules_top = sorted(merged_scored, key=lambda r: r.score, reverse=True)[:n]
                ml_ok = [s for s in merged_scored
                         if getattr(s, "ml_prob", None) is not None
                         and s.ml_prob >= _thr]
                ml_top = sorted(ml_ok, key=lambda r: r.score, reverse=True)[:n]

                # Which rule-top picks did the ML model veto?
                ml_top_syms = {s.symbol for s in ml_top}
                vetoed = [s for s in rules_top if s.symbol not in ml_top_syms]

                mc1, mc2 = st.columns(2)
                mc1.metric("Rules-only top", len(rules_top))
                mc2.metric("ML-approved top", len(ml_top),
                           delta=f"−{len(vetoed)} vetoed",
                           delta_color="inverse")

                def _mini_df(rows: list[StockScore]) -> pd.DataFrame:
                    # Single "Symbol" column that is also the clickable
                    # TradingView link -- no separate Chart column.
                    return pd.DataFrame([
                        {"Symbol": f"https://www.tradingview.com/chart/?symbol=NSE:{s.symbol}",
                         "Score": s.score,
                         "P(win)": (f"{s.ml_prob:.2f}"
                                    if getattr(s, "ml_prob", None) is not None
                                    else "?"),
                         "Price": s.price, "SL": s.stop_loss, "Target": s.target,
                         "R:R": s.risk_reward}
                        for s in rows
                    ])

                # Render the Symbol column as a link whose visible text is the
                # ticker (regex-extracted from the URL). One clickable cell,
                # no extra Chart column.
                def _mini_cfg(rows: list[StockScore]) -> dict:
                    return {
                        "Symbol": st.column_config.LinkColumn(
                            "Symbol",
                            help="Open on TradingView",
                            display_text=r"symbol=NSE:(.*)$",
                        ),
                    }

                col_left, col_right = st.columns(2)
                with col_left:
                    st.markdown("**\U0001F4CB Rules-only top**")
                    if rules_top:
                        st.dataframe(_mini_df(rules_top), width="stretch",
                                     hide_index=True,
                                     column_config=_mini_cfg(rules_top))
                    else:
                        st.info("No picks.")
                with col_right:
                    st.markdown(f"**\U0001F916 Rules + ML  (P \u2265 {_thr})**")
                    if ml_top:
                        st.dataframe(_mini_df(ml_top), width="stretch",
                                     hide_index=True,
                                     column_config=_mini_cfg(ml_top))
                    else:
                        st.warning(
                            "No picks pass the ML filter today. In the current "
                            "tape the model doesn't like any of your rule-approved "
                            "setups -- consider standing aside or lowering the "
                            "threshold on the ML Filter tab."
                        )

                if vetoed:
                    st.markdown(
                        f"##### \u274C Vetoed by ML  ({len(vetoed)} stocks)"
                    )
                    st.caption(
                        "These setups pass your rules but the meta-labeler's "
                        "estimated P(target-before-stop) is below the threshold. "
                        "Sorted by biggest disagreement (high rule score, low ML)."
                    )
                    veto_df = pd.DataFrame([
                        {"Symbol": f"https://www.tradingview.com/chart/?symbol=NSE:{s.symbol}",
                         "Rule Score": s.score,
                         "P(win)": (f"{s.ml_prob:.2f}"
                                    if getattr(s, "ml_prob", None) is not None
                                    else "?"),
                         "Deficit": (round(_thr - float(s.ml_prob), 2)
                                     if getattr(s, "ml_prob", None) is not None
                                     else "?"),
                         "Price": s.price,
                         "Sector": s.sector or "?",
                         "Why (top reason)": (s.reasons[0] if s.reasons else "")}
                        for s in vetoed
                    ])
                    st.dataframe(veto_df, width="stretch", hide_index=True,
                                 column_config={
                                     "Symbol": st.column_config.LinkColumn(
                                         "Symbol",
                                         help="Open on TradingView",
                                         display_text=r"symbol=NSE:(.*)$",
                                     ),
                                     "P(win)": st.column_config.TextColumn(
                                         "P(win)",
                                         help="ML meta-labeler probability that "
                                              "this setup hits target before stop.",
                                     ),
                                 })
        else:
            st.write("")
            st.caption(
                "\U0001F916 [ML Filter tab] Train a meta-labeler to see a "
                "side-by-side comparison of Rules-only vs ML-filtered picks here."
            )

    # --- Step 4: LLM re-rank ---
    if scored_by_source and st.session_state.get("_llm_enabled"):
        st.write("")
        section("Step 4 \u00b7 \U0001F916 LLM re-rank")
        st.caption(
            "\U0001F916 AI analysis is **opt-in** \u2014 it does not run automatically "
            "after a scan. Review the picks above, then click **Run LLM re-rank** "
            "below to have the AI analyse them."
        )
        provider = st.session_state.get("_llm_provider", "gemini")
        model = st.session_state.get("_llm_model") or ""
        alpha = float(st.session_state.get("_llm_alpha", 0.6))
        st.markdown(
            f'<span class="pill pill-blue">provider: {provider}</span>'
            f'<span class="pill pill-green">model: {model}</span>'
            f'<span class="pill pill-amber">α = {alpha:.2f}</span>',
            unsafe_allow_html=True,
        )

        merged_state: list[StockScore] = st.session_state.get("scored", [])

        # Strict rule: Step 4 re-ranks ONLY the "Rules + ML (P >= threshold)"
        # set from Step 3b. No fallback -- if the model isn't loaded or nothing
        # is approved, we explicitly refuse to run so the LLM never wastes
        # tokens (or money) on vetoed setups.
        try:
            import meta_labeler as _ml_for_llm
            _bundle_for_llm = _ml_for_llm.load_model()
        except Exception:
            _bundle_for_llm = None

        merged_top: list[StockScore] = []
        if _bundle_for_llm is None:
            st.warning(
                "\U0001F916 Step 4 is chained to Step 3b. Train a meta-labeler "
                "on the **ML Filter** tab first \u2014 the LLM only re-ranks the "
                "Rules + ML column."
            )
        else:
            _thr_llm = float(_bundle_for_llm.get("threshold", 0.55))
            # Ensure ML annotations exist even if the user never opened Step 3b.
            if merged_state and any(getattr(s, "ml_prob", None) is None
                                     for s in merged_state):
                with st.spinner("Scoring picks with the ML model\u2026"):
                    _annotate_ml_probs(merged_state, _bundle_for_llm)
                    st.session_state["scored"] = merged_state

            ml_ok = [s for s in merged_state
                     if getattr(s, "ml_prob", None) is not None
                     and s.ml_prob >= _thr_llm]
            merged_top = sorted(ml_ok, key=lambda r: r.score,
                                reverse=True)[:int(top_n)]

            st.markdown(
                f"<span class='pill pill-blue'>ML threshold P \u2265 {_thr_llm}</span>"
                f"<span class='pill pill-green'>ML-approved: {len(ml_ok)}</span>"
                f"<span class='pill pill-amber'>feeding LLM: {len(merged_top)}</span>",
                unsafe_allow_html=True,
            )
            if merged_top:
                st.caption(
                    "Same set as **Step 3b \u00b7 Rules + ML** column: "
                    + ", ".join(s.symbol for s in merged_top)
                )
            else:
                st.warning(
                    "No ML-approved candidates today. The LLM re-rank is "
                    "skipped so no tokens are burned on rejected setups. "
                    "Lower the ML threshold on the **ML Filter** tab if you "
                    "want a looser pool."
                )

        cR1, cR2 = st.columns([1, 3])
        if cR1.button("\u25B6\ufe0f Run LLM re-rank", type="primary",
                      disabled=not merged_top, use_container_width=True):
            with st.spinner(f"Calling {provider} ({model})…"):
                ranked = _run_llm_rerank(merged_top)
                if ranked is not None:
                    st.session_state["llm_ranked_merged"] = ranked
                    st.success(f"\u2705 Re-ranked {len(ranked)} candidates.")
        if cR2.button("Clear LLM result", use_container_width=True,
                      disabled="llm_ranked_merged" not in st.session_state):
            st.session_state.pop("llm_ranked_merged", None)

        ranked_rows = st.session_state.get("llm_ranked_merged")
        if ranked_rows:
            _render_llm_ranked(ranked_rows, save_prefix="merged")
        elif merged_top:
            st.caption(
                "Click **Run LLM re-rank** to ask the LLM to score and re-rank. "
                "For Gemini (default, free personal tier) paste your key from "
                "https://aistudio.google.com/apikey into the sidebar, or set "
                "`GEMINI_API_KEY`. For Ollama run `ollama serve` and "
                "`ollama pull <model>`."
            )
    elif scored_by_source:
        st.write("")
        st.caption(
            "💡 Enable **LLM re-rank** in the sidebar to add an AI conviction "
            "score and TRADE/WATCH/SKIP verdict on top of the rule ranking."
        )
