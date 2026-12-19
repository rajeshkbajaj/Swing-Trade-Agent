"""ML Filter section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import backtest as bt
import config
import pandas as pd
import streamlit as st
from chartink_client import fetch_chartink_symbols
from dataclasses import asdict
from fno_list import FNO_SYMBOLS
from instrument_filter import filter_equities

def render(*, _chartink_api_union, _store_chartink_api_symbols, section) -> None:
    section("\U0001F916  ML meta-labeler")
    st.caption(
        "Trains a gradient-boosted classifier to predict P(target-hit-before-stop) "
        "for rule-approved setups. Once trained, Pro Scan can use it to filter "
        "out low-probability signals -- typically lifts win rate 5-10 pts."
    )

    try:
        import meta_labeler as ml_mod
        _ML_OK = True
    except Exception as _e:
        _ML_OK = False
        st.error(f"meta_labeler import failed: {_e}")

    if _ML_OK:
        # ---- Existing model status ----
        bundle = ml_mod.load_model()
        with st.container(border=True):
            st.markdown("##### \U0001F5C2\ufe0f Trained model status")
            if bundle is None:
                st.info("No model found yet. Train one below.")
            else:
                m = bundle.get("metrics", {})
                bcol = st.columns(6)
                bcol[0].metric("Backend", m.get("backend", "?"))
                bcol[1].metric("AUC", m.get("auc", 0))
                bcol[2].metric("Precision", m.get("precision", 0))
                bcol[3].metric("Recall", m.get("recall", 0))
                bcol[4].metric("Samples", m.get("n_samples", 0))
                bcol[5].metric("Base rate", m.get("base_rate", 0))
                st.caption(
                    f"Threshold: {bundle.get('threshold', 0.55)}  \u00b7 "
                    f"trained at {m.get('trained_at', 'unknown')}  \u00b7 "
                    f"features: {len(bundle.get('features', []))}"
                )

        # ---- Training controls ----
        with st.container(border=True):
            st.markdown("##### \U0001F3CB\ufe0f Train / retrain")
            tc1, tc2, tc3, tc4 = st.columns(4)
            ml_universe_choice = tc1.selectbox(
                "Training universe",
                [
                    "Chartink URL fetch",
                    "Chartink API clause",
                    "All Chartink sources (merged)",
                    "Default (NIFTY-ish 35)",
                    "F&O universe",
                    "Last scan symbols",
                    "Custom",
                ],
                key="ml_universe_choice",
                help="Chartink options use the symbols currently in the sidebar's "
                     "fetched lists (before any scoring). Use these to train the "
                     "model on setups from your own scanner.",
            )
            ml_min_score_train = tc2.number_input(
                "Signal min score", 40, 100,
                int(getattr(config, "ML_TRAINING_MIN_SCORE", 60)),
                step=5, key="ml_min_score_train",
                help="Any bar with rule score >= this becomes a training row.",
            )
            ml_max_hold_train = tc3.number_input(
                "Max hold days", 3, 60,
                int(getattr(config, "ML_TRAINING_MAX_HOLD", 15)),
                key="ml_max_hold_train",
            )
            ml_threshold = tc4.slider(
                "Take-signal threshold", 0.30, 0.90,
                float(getattr(config, "ML_MIN_PROB", 0.55)),
                step=0.01, key="ml_threshold",
                help="P(win) >= this -> take the trade at inference time.",
            )
            ml_apply_regime_train = st.toggle(
                "Point-in-time regime filter during training",
                value=False, key="ml_apply_regime_train",
                help="Only collect training rows where the historical regime allowed longs.",
            )

            if ml_universe_choice == "Default (NIFTY-ish 35)":
                ml_universe = bt.DEFAULT_UNIVERSE
            elif ml_universe_choice == "F&O universe":
                ml_universe = sorted(FNO_SYMBOLS)
            elif ml_universe_choice == "Last scan symbols":
                ml_universe = [s.symbol for s in st.session_state.get("scored", [])]
                if not ml_universe:
                    st.warning("No scan results yet -- run the Scan tab first.")
            elif ml_universe_choice == "Chartink URL fetch":
                ml_universe = list(st.session_state.get("chartink_url_symbols", []) or [])
                if not ml_universe:
                    st.warning("No Chartink URL symbols in session. Use "
                               "**Fetch from URL** in the sidebar first.")
            elif ml_universe_choice == "Chartink API clause":
                ml_universe = _chartink_api_union()
                if not ml_universe:
                    _wc1, _wc2 = st.columns([3, 1])
                    _wc1.warning("No API-clause symbols in session. Use "
                                  "**Fetch broad list** in the sidebar, or "
                                  "fetch inline \u2192")
                    if _wc2.button("\U0001F4E1 Fetch now",
                                   key="ml_inline_fetch_api",
                                   use_container_width=True):
                        with st.spinner("Querying Chartink API\u2026"):
                            try:
                                _syms = fetch_chartink_symbols(config.SCAN_CLAUSE)
                                if config.EXCLUDE_NON_EQUITY:
                                    _syms = filter_equities(_syms)
                                _store_chartink_api_symbols(_syms)
                                st.session_state.pop("scored_by_source", None)
                                st.success(f"\u2705 {len(_syms)} symbols fetched")
                                st.rerun()
                            except Exception as _e:
                                st.error(f"API fetch failed: {_e}")
            elif ml_universe_choice == "All Chartink sources (merged)":
                seen: set[str] = set()
                ml_universe = []
                # Sidebar sources...
                for _k in ("chartink_url_symbols", "api_symbols", "broad_api_symbols"):
                    for _s in st.session_state.get(_k, []) or []:
                        if _s not in seen:
                            seen.add(_s)
                            ml_universe.append(_s)
                # ...plus every fetched Links-tab scanner.
                _link_syms_map = st.session_state.get("chartink_link_symbols", {}) or {}
                for _ln in st.session_state.get("chartink_links", []) or []:
                    for _s in _link_syms_map.get(_ln.get("name"), []) or []:
                        if _s not in seen:
                            seen.add(_s)
                            ml_universe.append(_s)
                if not ml_universe:
                    st.warning("No Chartink symbols fetched yet. "
                               "Use the sidebar or the **Links** tab to fetch a list first.")
            else:
                _text = st.text_area("Symbols (one per line)", height=120, key="ml_custom_txt")
                ml_universe = [s.strip().upper() for s in _text.splitlines() if s.strip()]

            st.caption(f"Universe size: **{len(ml_universe)}**")
            ml_train_btn = st.button(
                "\u25B6\ufe0f  Build training set & train",
                type="primary", disabled=not ml_universe, use_container_width=True,
                key="ml_train_btn",
            )

            if ml_train_btn:
                prog = st.progress(0.0, text="Collecting training rows\u2026")

                def _cb(i, total, sym):
                    prog.progress(i / max(1, total), text=f"[{i}/{total}] {sym}")

                with st.spinner("Walking history for signal rows\u2026"):
                    try:
                        train_df = ml_mod.build_training_data(
                            ml_universe,
                            min_score=int(ml_min_score_train),
                            max_hold_days=int(ml_max_hold_train),
                            apply_regime=bool(ml_apply_regime_train),
                            progress_cb=_cb,
                        )
                    except Exception as _e:
                        prog.empty()
                        st.error(f"Training-set build failed: {_e}")
                        train_df = None
                prog.empty()

                if train_df is not None and not train_df.empty:
                    st.info(f"Collected **{len(train_df)}** signal rows "
                            f"(win rate = {train_df['label'].mean() * 100:.1f}%).")
                    st.session_state["ml_train_df"] = train_df
                    with st.spinner("Fitting classifier (TimeSeriesSplit CV)\u2026"):
                        try:
                            model, metrics, held_out = ml_mod.train_model(
                                train_df, threshold=float(ml_threshold),
                            )
                            path = ml_mod.save_model(model, metrics,
                                                     threshold=float(ml_threshold))
                            st.success(f"\u2705 Model saved to `{path.name}` "
                                       f"(AUC={metrics.auc}, precision={metrics.precision}).")
                            # Force a re-load banner refresh on next rerun.
                            st.session_state["ml_last_metrics"] = metrics.to_dict()
                        except Exception as _e:
                            st.error(f"Training failed: {_e}")
                elif train_df is not None:
                    st.warning("No qualifying signal rows collected. "
                               "Lower the min score or widen the universe.")

        # ---- Latest metrics & feature importance ----
        last_metrics = (st.session_state.get("ml_last_metrics")
                        or (bundle.get("metrics") if bundle else None))
        if last_metrics:
            with st.container(border=True):
                st.markdown("##### \U0001F4CA Diagnostics")
                mc = st.columns(4)
                mc[0].metric("Held-out AUC", last_metrics.get("auc", 0))
                mc[1].metric("Precision", last_metrics.get("precision", 0))
                mc[2].metric("Recall", last_metrics.get("recall", 0))
                mc[3].metric("F1", last_metrics.get("f1", 0))
                fold_aucs = last_metrics.get("fold_aucs") or []
                if fold_aucs:
                    st.caption(f"CV per-fold AUCs: {fold_aucs}  "
                               f"(mean {sum(fold_aucs)/len(fold_aucs):.3f})")
                cm = last_metrics.get("confusion")
                if cm and len(cm) == 2:
                    tn, fp = cm[0]
                    fn, tp = cm[1]
                    st.caption(
                        f"Confusion matrix (held-out): "
                        f"TP={tp} FP={fp} FN={fn} TN={tn}"
                    )

                imp = last_metrics.get("feature_importance") or {}
                if imp:
                    imp_df = (pd.DataFrame({"feature": list(imp.keys()),
                                            "importance": list(imp.values())})
                              .sort_values("importance", ascending=False))
                    st.markdown("**Feature importance**")
                    st.bar_chart(imp_df.set_index("feature")["importance"], height=280)

        train_df_state = st.session_state.get("ml_train_df")
        if train_df_state is not None and not train_df_state.empty:
            with st.expander("Preview training rows"):
                st.dataframe(train_df_state.tail(50), width="stretch", hide_index=True)
                st.download_button(
                    "\u2B07\ufe0f Training set CSV",
                    train_df_state.to_csv(index=False),
                    file_name="meta_training_rows.csv", mime="text/csv",
                    key="ml_train_csv",
                )

        # ----------------------------------------------------------------
        # A/B TEST -- honestly measure the ML filter's impact by training on
        # the first N% of history and comparing baseline vs ML-filtered
        # backtests on the remaining out-of-sample tail. This is the ONLY
        # honest way to answer "is my ML model worth using?".
        # ----------------------------------------------------------------
        with st.container(border=True):
            st.markdown("##### \U0001F9EA A/B test  \u00b7  baseline vs ML-filtered")
            st.caption(
                "Splits the lookback into train / test by date, trains the "
                "meta-model on the train window, then runs two out-of-sample "
                "backtests on the test window: WITHOUT the ML filter and "
                "WITH it. Directly answers whether the model actually helps."
            )

            ab_c1, ab_c2, ab_c3, ab_c4 = st.columns(4)
            ab_universe_choice = ab_c1.selectbox(
                "A/B universe",
                [
                    "Chartink URL fetch",
                    "Chartink API clause",
                    "All Chartink sources (merged)",
                    "Default (NIFTY-ish 35)",
                    "F&O universe",
                    "Last scan symbols",
                    "Custom",
                ],
                key="ab_universe_choice",
            )
            ab_train_frac = ab_c2.slider(
                "Train fraction", 0.5, 0.85, 0.70, step=0.05, key="ab_train_frac",
                help="Fraction of the lookback used for training. The rest is out-of-sample.",
            )
            ab_min_score = ab_c3.number_input(
                "MIN_SCORE (entry)", 40, 100, 70, step=5, key="ab_min_score",
            )
            ab_threshold = ab_c4.slider(
                "ML threshold", 0.30, 0.90, 0.55, step=0.01, key="ab_threshold",
            )
            ab_apply_regime = st.toggle(
                "Apply regime filter in both baseline & ML runs",
                value=False, key="ab_apply_regime",
                help="Keep this OFF for the cleanest comparison of ML's marginal effect.",
            )

            if ab_universe_choice == "Default (NIFTY-ish 35)":
                ab_universe = bt.DEFAULT_UNIVERSE
            elif ab_universe_choice == "F&O universe":
                ab_universe = sorted(FNO_SYMBOLS)
            elif ab_universe_choice == "Last scan symbols":
                ab_universe = [s.symbol for s in st.session_state.get("scored", [])]
            elif ab_universe_choice == "Chartink URL fetch":
                ab_universe = list(st.session_state.get("chartink_url_symbols", []) or [])
                if not ab_universe:
                    st.warning("No Chartink URL symbols in session. "
                               "Use **Fetch from URL** in the sidebar first.")
            elif ab_universe_choice == "Chartink API clause":
                ab_universe = _chartink_api_union()
                if not ab_universe:
                    _wc1, _wc2 = st.columns([3, 1])
                    _wc1.warning("No API-clause symbols in session. "
                                 "Use **Fetch broad list** in the sidebar, or "
                                  "fetch inline \u2192")
                    if _wc2.button("\U0001F4E1 Fetch now",
                                   key="ab_inline_fetch_api",
                                   use_container_width=True):
                        with st.spinner("Querying Chartink API\u2026"):
                            try:
                                _syms = fetch_chartink_symbols(config.SCAN_CLAUSE)
                                if config.EXCLUDE_NON_EQUITY:
                                    _syms = filter_equities(_syms)
                                _store_chartink_api_symbols(_syms)
                                st.session_state.pop("scored_by_source", None)
                                st.success(f"\u2705 {len(_syms)} symbols fetched")
                                st.rerun()
                            except Exception as _e:
                                st.error(f"API fetch failed: {_e}")
            elif ab_universe_choice == "All Chartink sources (merged)":
                _seen: set[str] = set()
                ab_universe = []
                # Sidebar sources...
                for _k in ("chartink_url_symbols", "api_symbols", "broad_api_symbols"):
                    for _s in st.session_state.get(_k, []) or []:
                        if _s not in _seen:
                            _seen.add(_s)
                            ab_universe.append(_s)
                # ...plus every fetched Links-tab scanner.
                _link_syms_map = st.session_state.get("chartink_link_symbols", {}) or {}
                for _ln in st.session_state.get("chartink_links", []) or []:
                    for _s in _link_syms_map.get(_ln.get("name"), []) or []:
                        if _s not in _seen:
                            _seen.add(_s)
                            ab_universe.append(_s)
                if not ab_universe:
                    st.warning("No Chartink symbols fetched yet. "
                               "Use the sidebar or the **Links** tab to fetch a list first.")
            else:
                _txt = st.text_area("Symbols (one per line)", height=100, key="ab_custom_txt")
                ab_universe = [s.strip().upper() for s in _txt.splitlines() if s.strip()]

            st.caption(f"Universe size: **{len(ab_universe)}**")
            ab_run = st.button(
                "\u25B6\ufe0f  Run A/B test",
                type="primary", disabled=not ab_universe, use_container_width=True,
                key="ab_run",
            )

            if ab_run:
                # 1) Determine the train/test split date from the first
                #    symbol we can prepare (backtests share the same date range).
                from backtest import BTParams, prepare_cached, run_universe, summarize
                span = None
                for sym in ab_universe:
                    _df = prepare_cached(sym)
                    if _df is not None and len(_df) > 30:
                        span = (_df.index[0], _df.index[-1])
                        break
                if span is None:
                    st.error("Could not determine date range from universe.")
                else:
                    from datetime import timedelta
                    start, end = span
                    span_days = (end - start).days
                    split = start + timedelta(days=int(span_days * float(ab_train_frac)))
                    st.caption(f"Train: **{start.date()} \u2192 {split.date()}**  "
                               f"\u00b7 Test: **{split.date()} \u2192 {end.date()}**")

                    # 2) Build training rows CAPPED at the split date.
                    prog = st.progress(0.0, text="Collecting training rows\u2026")

                    def _cb(i, total, sym):
                        prog.progress(i / max(1, total), text=f"[{i}/{total}] {sym}")

                    try:
                        train_df = ml_mod.build_training_data(
                            ab_universe, min_score=int(ab_min_score),
                            max_hold_days=15,
                            apply_regime=bool(ab_apply_regime),
                            date_to=split, progress_cb=_cb,
                        )
                    except Exception as _e:
                        prog.empty()
                        st.error(f"Training-set build failed: {_e}")
                        train_df = None
                    prog.empty()

                    if train_df is None or train_df.empty or train_df["label"].nunique() < 2:
                        st.warning("Not enough diverse training rows in the train window.")
                    else:
                        st.info(f"Collected {len(train_df)} in-sample training rows "
                                f"(win rate {train_df['label'].mean()*100:.1f}%). "
                                f"Fitting classifier\u2026")

                        try:
                            model, metrics, _held = ml_mod.train_model(
                                train_df, threshold=float(ab_threshold),
                            )
                            ab_bundle = {
                                "model": model,
                                "features": ml_mod.FEATURE_COLUMNS,
                                "threshold": float(ab_threshold),
                                "metrics": metrics.to_dict(),
                            }
                        except Exception as _e:
                            st.error(f"Training failed: {_e}")
                            ab_bundle = None

                        if ab_bundle is not None:
                            # 3) Run BOTH backtests on the same test window.
                            base_params = BTParams(
                                min_score=int(ab_min_score), max_hold_days=15,
                                apply_regime=bool(ab_apply_regime),
                                date_from=split,
                            )
                            ml_params = BTParams(
                                min_score=int(ab_min_score), max_hold_days=15,
                                apply_regime=bool(ab_apply_regime),
                                date_from=split,
                                ml_bundle=ab_bundle,
                            )

                            with st.spinner("Running baseline backtest (no ML)\u2026"):
                                base_trades = run_universe(
                                    ab_universe, base_params, workers=config.MAX_WORKERS
                                )
                            with st.spinner("Running ML-filtered backtest\u2026"):
                                ml_trades = run_universe(
                                    ab_universe, ml_params, workers=config.MAX_WORKERS
                                )

                            base_sum = summarize(base_trades)
                            ml_sum = summarize(ml_trades)

                            # 4) Present side-by-side.
                            st.markdown("###### Out-of-sample results")

                            def _get(d, k, default=0):
                                v = d.get(k, default)
                                return v if v != float("inf") else "\u221E"

                            def _delta(a, b, better_high=True):
                                try:
                                    da = float(a); db = float(b)
                                except Exception:
                                    return None
                                d = db - da
                                good = (d > 0) if better_high else (d < 0)
                                return d, good

                            rows = [
                                ("trades", "trades", True),
                                ("win_rate_%", "Win rate %", True),
                                ("avg_R", "Avg R", True),
                                ("total_R", "Total R", True),
                                ("profit_factor", "Profit factor", True),
                                ("expectancy_R", "Expectancy R", True),
                                ("max_drawdown_R", "Max DD (R)", False),
                                ("sharpe_per_trade", "Sharpe/trade", True),
                                ("avg_days_held", "Avg days held", True),
                            ]

                            comp_rows = []
                            for k, label, better_high in rows:
                                b = base_sum.get(k, 0)
                                m = ml_sum.get(k, 0)
                                # Delta symbol
                                try:
                                    diff = float(m) - float(b)
                                    if diff == 0:
                                        arrow = "\u2192"
                                    elif (diff > 0) == better_high:
                                        arrow = "\u2B06"
                                    else:
                                        arrow = "\u2B07"
                                    diff_s = f"{arrow} {diff:+.2f}"
                                except Exception:
                                    diff_s = ""
                                comp_rows.append({
                                    "Metric": label,
                                    "Baseline": _get(base_sum, k),
                                    "ML-filtered": _get(ml_sum, k),
                                    "Change": diff_s,
                                })

                            st.dataframe(
                                pd.DataFrame(comp_rows),
                                width="stretch", hide_index=True,
                            )

                            # Verdict heuristic.
                            base_e = float(base_sum.get("avg_R", 0) or 0)
                            ml_e = float(ml_sum.get("avg_R", 0) or 0)
                            base_wr = float(base_sum.get("win_rate_%", 0) or 0)
                            ml_wr = float(ml_sum.get("win_rate_%", 0) or 0)
                            base_dd = float(base_sum.get("max_drawdown_R", 0) or 0)
                            ml_dd = float(ml_sum.get("max_drawdown_R", 0) or 0)
                            if ml_e > base_e and ml_wr >= base_wr - 2 and ml_dd >= base_dd:
                                st.success(
                                    f"\u2705 ML filter improves out-of-sample expectancy "
                                    f"({base_e:+.2f}R \u2192 {ml_e:+.2f}R) with equal or "
                                    f"better drawdown. Worth turning on."
                                )
                            elif ml_e > base_e * 1.1:
                                st.info(
                                    f"ML filter increases expectancy "
                                    f"({base_e:+.2f}R \u2192 {ml_e:+.2f}R) but changes "
                                    f"the risk profile -- check drawdown & win-rate columns."
                                )
                            else:
                                st.warning(
                                    "ML filter did not clearly improve out-of-sample "
                                    "metrics. Try more symbols, a longer lookback, or a "
                                    "different threshold."
                                )

                            # Store for CSV export.
                            st.session_state["ab_base_trades"] = [asdict(t) for t in base_trades]
                            st.session_state["ab_ml_trades"] = [asdict(t) for t in ml_trades]

            # CSV downloads if we have run an A/B before.
            _ab_base = st.session_state.get("ab_base_trades")
            _ab_ml = st.session_state.get("ab_ml_trades")
            if _ab_base and _ab_ml:
                dcol1, dcol2 = st.columns(2)
                dcol1.download_button(
                    "\u2B07\ufe0f Baseline trades CSV",
                    pd.DataFrame(_ab_base).to_csv(index=False),
                    file_name="ab_baseline_trades.csv", mime="text/csv",
                    key="ab_base_csv",
                )
                dcol2.download_button(
                    "\u2B07\ufe0f ML-filtered trades CSV",
                    pd.DataFrame(_ab_ml).to_csv(index=False),
                    file_name="ab_ml_trades.csv", mime="text/csv",
                    key="ab_ml_csv",
                )
