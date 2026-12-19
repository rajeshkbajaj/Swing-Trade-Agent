"""Results section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import a_plus_analysis
import config
import pandas as pd
import re
import streamlit as st
from chartink_client import fetch_chartink_symbols
from datetime import datetime
from fno_list import FNO_SYMBOLS
from instrument_filter import filter_equities

def render(*, _chartink_api_union, _rc_html_table, _store_chartink_api_symbols, section) -> None:
    section("\U0001F4C5 Upcoming results \u00b7 prev-quarter comparison \u00b7 calibrated prediction")
    st.caption(
        "Lists stocks announcing quarterly results within the chosen window "
        "(default 15 days). Uses the **official NSE event calendar** as the primary "
        "date source (Yahoo as fallback), shows the last reported quarter, and a "
        "**statistical projection** for the upcoming quarter with a ~1\u03C3 range. "
        "**Confidence** is calibrated against this tool's own past predictions "
        "once enough of them have been graded. Decision-support only \u2014 "
        "not a fundamental forecast."
    )

    # ---- global accuracy panel ----
    try:
        from predictions_log import (
            log_summary, backfill_actuals, scorecard, scorecard_summary,
            no_data_rows, backfill_candidates, last_backfill_report,
        )
        _summary = log_summary()
    except Exception:
        _summary = {"total": 0, "graded": 0, "no_data": 0, "global_mape_pct": None}
        backfill_actuals = None  # type: ignore
        scorecard = None  # type: ignore
        scorecard_summary = None  # type: ignore
        no_data_rows = None  # type: ignore
        backfill_candidates = None  # type: ignore
        last_backfill_report = None  # type: ignore

    _mcol1, _mcol2, _mcol3 = st.columns(3)
    _mcol1.metric("Predictions logged", _summary["total"])
    _mcol2.metric("Graded (actuals in)", _summary["graded"])
    _mape = _summary.get("global_mape_pct")
    _mcol3.metric("Global revenue MAPE", f"{_mape:.1f}%" if _mape is not None else "\u2013",
                  help="Mean Absolute % Error across every graded prediction. "
                       "Lower = better. <10 excellent, 10\u201320 usable, >30 weak.")

    # ---- backfill actuals (grading engine) ------------------------------
    # A prediction is worthless until it is graded against the printed result.
    # This panel shows exactly what is queued, why the rest is not, and what
    # happened on the last run -- previously it could only say "no candidates"
    # and guess at the reason.
    with st.expander("\U0001F504 Backfill actuals (grade past predictions)",
                     expanded=bool(_summary["total"] and not _summary["graded"])):
        _bf1, _bf2, _bf3, _bf4 = st.columns([1, 1, 1, 1])
        with _bf1:
            _rc_grade_wait = st.number_input(
                "Grade after (days)", min_value=1, max_value=120, value=20, step=1,
                key="rc_grade_wait",
                help=(
                    "How many days after a quarter-end to wait before trying to "
                    "grade. Large caps report ~15\u201325 days after quarter-end; "
                    "smallcaps take 45\u201360. Lower = grade sooner but more "
                    "'no data yet' misses."
                ),
            )
        with _bf2:
            _bf_scope = st.selectbox(
                "Scope", ["All logged predictions", "Symbols in current table"],
                index=0, key="rc_bf_scope",
                help="Restrict grading to the symbols in the results table above "
                     "\u2014 much faster when you only care about today's names.",
            )
        with _bf3:
            _bf_workers = st.number_input(
                "Workers", min_value=1, max_value=16, value=6, step=1,
                key="rc_bf_workers",
                help="Concurrent per-symbol fetches. Lower this on a slow or "
                     "proxied network.",
            )
        with _bf4:
            _bf_budget = st.number_input(
                "Max time (s)", min_value=20, max_value=900, value=180, step=20,
                key="rc_bf_budget",
                help="Hard cap on the run. Rows not reached stay queued for the "
                     "next click \u2014 the UI can never hang on a stuck source.",
            )

        _bfo1, _bfo2, _bfo3 = st.columns(3)
        with _bfo1:
            _bf_force = st.checkbox(
                "\u26A0\uFE0F Force retry (ignore cooldown)",
                value=False, key="rc_backfill_force",
                help="Re-hit every eligible row now, ignoring the progressive "
                     "backoff (6h \u2192 24h \u2192 72h \u2192 1w) that stops us from "
                     "hammering sources for results that simply aren't out yet.",
            )
        with _bfo2:
            _bf_yahoo = st.checkbox(
                "Allow Yahoo fallback", value=False, key="rc_bf_yahoo",
                help="Yahoo is disabled in the live forecaster and its revenue "
                     "definition often differs from Screener/MoneyControl, so "
                     "grading against it can inflate MAPE. Enable only if the "
                     "Indian sources are unavailable.",
            )
        with _bfo3:
            _bf_partial = st.checkbox(
                "Complete partial grades", value=True, key="rc_bf_partial",
                help="Revisit rows that got revenue but no EPS. Without this, "
                     "a half-graded row is never retried and the EPS half of "
                     "the scorecard is lost forever.",
            )

        # ---- queue preview (no network) ---------------------------------
        _bf_syms = None
        if _bf_scope == "Symbols in current table":
            _tbl = st.session_state.get("results_calendar_df")
            if _tbl is not None and not _tbl.empty and "Symbol" in _tbl.columns:
                _bf_syms = _tbl["Symbol"].astype(str).tolist()
            else:
                st.caption("\u2139\uFE0F No table on screen yet \u2014 scope falls back to all predictions.")

        _plan = None
        if backfill_candidates is not None:
            try:
                _plan = backfill_candidates(
                    symbols=_bf_syms,
                    min_days=int(_rc_grade_wait),
                    retry_after_hours=(0.0 if _bf_force else 6.0),
                    include_partial=bool(_bf_partial),
                )
            except Exception as _pe:
                st.caption(f"Could not build queue preview: {_pe}")

        if _plan:
            _c = _plan["counts"]
            st.caption(
                f"**Queue:** {_c['eligible']} ready \u00b7 {_c['already_graded']} already graded \u00b7 "
                f"{_c['not_due']} not due yet \u00b7 {_c['cooling_down']} cooling down \u00b7 "
                f"{_c['exhausted']} given up \u00b7 {_c['no_quarter']} unusable"
                + (f" \u00b7 {_c['filtered_out']} out of scope" if _c["filtered_out"] else "")
            )
            if _c["eligible"] == 0:
                _hints = []
                if _c["not_due"]:
                    _hints.append(
                        f"{_c['not_due']} row(s) are still inside the "
                        f"**{int(_rc_grade_wait)}-day** wait"
                        + (f" (earliest becomes eligible **{_plan['next_eligible_date']}**)"
                           if _plan.get("next_eligible_date") else "")
                        + " \u2014 lower *Grade after (days)* to include them"
                    )
                if _c["cooling_down"]:
                    _hints.append(
                        f"{_c['cooling_down']} row(s) are in backoff"
                        + (f" (next retry in ~{_plan['next_retry_in_hours']}h)"
                           if _plan.get("next_retry_in_hours") is not None else "")
                        + " \u2014 tick **Force retry** to override"
                    )
                if _c["exhausted"]:
                    _hints.append(
                        f"{_c['exhausted']} row(s) failed 8 times and were given up on "
                        "(usually delisted or renamed symbols)"
                    )
                if not _hints and _c["already_graded"]:
                    _hints.append("everything logged has already been graded \u2705")
                st.info("Nothing to grade right now: " + "; ".join(_hints) + ".")
            else:
                with st.expander(f"Preview the {_c['eligible']} queued row(s)", expanded=False):
                    st.html(_rc_html_table(
                        pd.DataFrame(_plan["eligible"]).drop(columns=["key"], errors="ignore"),
                    ))

        _run_bf = (backfill_actuals is not None and st.button(
            "\U0001F504 Backfill actuals",
            key="rc_backfill_btn",
            type="primary",
            disabled=bool(_plan and _plan["counts"]["eligible"] == 0),
            help="Fetch the actual reported Revenue/EPS for every queued quarter "
                 "and grade our prediction. Tries the SAME source the forecast "
                 "was built from first, so we don't compare consolidated "
                 "numbers against standalone ones.",
        ))

        if _run_bf:
            import time as _bf_time
            _bf_t0 = _bf_time.perf_counter()
            _prog = st.progress(0.0, text="Backfill: preparing\u2026")

            def _bf_cb(done, total, phase):
                try:
                    frac = min(1.0, done / max(1, total))
                    _el = _bf_time.perf_counter() - _bf_t0
                    _prog.progress(frac, text=f"Backfill {done}/{total} \u00b7 {phase} \u00b7 {_el:.0f}s elapsed")
                except Exception:
                    pass

            try:
                checked, filled = backfill_actuals(
                    symbols=_bf_syms,
                    min_days=int(_rc_grade_wait),
                    max_workers=int(_bf_workers),
                    retry_after_hours=(0.0 if _bf_force else 6.0),
                    progress_cb=_bf_cb,
                    allow_yahoo=bool(_bf_yahoo),
                    include_partial=bool(_bf_partial),
                    time_budget_s=float(_bf_budget),
                )
                _prog.empty()
                # Stash the result and rerun so the summary metrics / scorecard
                # above pick up the new actuals. The report is rendered from
                # session state below so it survives the rerun.
                _rep = last_backfill_report() if last_backfill_report else {}
                st.session_state["rc_bf_result"] = {
                    "checked": checked, "filled": filled,
                    "sources": _rep.get("sources") or {},
                    "rows": _rep.get("rows") or [],
                    "elapsed_s": round(_bf_time.perf_counter() - _bf_t0, 1),
                    "at": datetime.now().strftime("%H:%M:%S"),
                }
                st.rerun()
            except Exception as e:
                _prog.empty()
                st.error(f"Backfill failed after {_bf_time.perf_counter() - _bf_t0:.1f}s: {e}")

        # ---- last run report (survives the post-backfill rerun) ----------
        _bfr = st.session_state.get("rc_bf_result")
        if _bfr:
            _blocked = [s for s, ok in (_bfr.get("sources") or {}).items() if not ok]
            if _blocked:
                st.warning(
                    "\u26A0\uFE0F Unreachable source(s) skipped on the last run: "
                    + ", ".join(_blocked)
                    + ". Grades may be missing for symbols only covered there."
                )
            if _bfr["checked"] == 0:
                st.info("Last run attempted nothing \u2014 see the queue breakdown above.")
            elif _bfr["filled"]:
                st.success(
                    f"\u2705 Last run ({_bfr['at']}): graded **{_bfr['filled']}** of "
                    f"{_bfr['checked']} attempted in {_bfr.get('elapsed_s', '?')}s. "
                    "The scorecard and per-symbol confidence now include them."
                )
            else:
                st.warning(
                    f"Last run ({_bfr['at']}): attempted {_bfr['checked']}, graded 0 \u2014 "
                    "the sources have no printed numbers for those quarters yet. "
                    "Those rows are now in backoff and will be retried automatically."
                )

            if _bfr.get("rows"):
                with st.expander(f"Run detail ({len(_bfr['rows'])} row(s))",
                                 expanded=bool(_bfr["filled"])):
                    _det_df = pd.DataFrame(_bfr["rows"])

                    def _colour_gap(v):
                        try:
                            x = abs(float(v))
                        except Exception:
                            return ""
                        # >45d would have been rejected; >25d is worth a look.
                        if x <= 10:
                            return "background-color:#c8e6c9;color:#1b5e20;"
                        if x <= 25:
                            return "background-color:#fff9c4;color:#795548;"
                        return "background-color:#ffcdd2;color:#b71c1c;font-weight:600;"

                    st.html(_rc_html_table(_det_df, colour={"Gap (d)": _colour_gap}))
                    st.caption(
                        "**Gap (d)** = distance between the quarter we predicted and "
                        "the quarter the actual came from. Anything above ~25 days "
                        "deserves a manual check \u2014 a mis-aligned quarter shows up as "
                        "forecast error the model never actually made. "
                        "**Source** vs **Pred source**: when they differ, revenue "
                        "definitions may differ too (consolidated vs standalone)."
                    )
            if st.button("Clear last-run report", key="rc_bf_clear"):
                st.session_state.pop("rc_bf_result", None)
                st.rerun()


    # ---- prediction accuracy scorecard (predicted vs actual) ----
    # Simplified: four headline numbers, one readable table, and the full
    # audit table tucked into an expander.
    if scorecard is not None:
        with st.expander("\U0001F4CA Prediction accuracy: our call vs actual result", expanded=False):
            try:
                _sc_rows = scorecard()
                _sc_sum = scorecard_summary() or {}
            except Exception as _e:
                _sc_rows, _sc_sum = [], {}
                st.error(f"Could not build scorecard: {_e}")

            if not _sc_rows:
                st.info(
                    "No graded predictions yet. After a company reports, click "
                    "**\U0001F504 Backfill actuals** above to grade them."
                )
            else:
                _sc_df = pd.DataFrame(_sc_rows)
                _rhr = _sc_sum.get("rev_hit_rate")
                _rm = _sc_sum.get("rev_mape")
                _dhr = _sc_sum.get("direction_hit_rate")
                _k1, _k2, _k3, _k4 = st.columns(4)
                _k1.metric("Graded predictions", int(_sc_sum.get("n_graded") or len(_sc_rows)))
                _k2.metric(
                    "Revenue within 10%",
                    f"{_rhr:.0f}%" if _rhr is not None else "\u2013",
                    help=f"Share of predictions whose revenue was within 10% of the actual "
                         f"(n={_sc_sum.get('n_rev_scored', 0)}).",
                )
                _k3.metric(
                    "Avg revenue error",
                    f"{_rm:.1f}%" if _rm is not None else "\u2013",
                    help="Mean absolute % error of predicted revenue. Lower is better.",
                )
                _k4.metric(
                    "Direction correct",
                    f"{_dhr:.0f}%" if _dhr is not None else "\u2013",
                    help="For A/A+ (bullish) and Avoid (bearish) calls: did actual revenue "
                         "move that way versus the same quarter last year? "
                         f"(n={_sc_sum.get('n_direction_scored', 0)})",
                )

                _view = pd.DataFrame({
                    "Symbol": _sc_df["Symbol"],
                    "Agent predicted rev (\u20B9cr)": _sc_df["Pred Revenue (\u20B9cr)"],
                    "Actual rev (\u20B9cr)": _sc_df["Actual Revenue (\u20B9cr)"],
                })

                st.html(_rc_html_table(_view, fmt={
                    "Agent predicted rev (\u20B9cr)": "{:,.0f}",
                    "Actual rev (\u20B9cr)": "{:,.0f}",
                }))

                with st.expander("Full audit table & download", expanded=False):
                    st.html(_rc_html_table(_sc_df))
                    st.download_button(
                        "\u2B07\uFE0F Download scorecard CSV",
                        _sc_df.to_csv(index=False).encode("utf-8"),
                        file_name=f"prediction_scorecard_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                        mime="text/csv",
                        key="rc_sc_dl",
                    )

            # Predictions still waiting for the company to report.
            try:
                from predictions_log import _load
                _pred_data = _load()
                _pending = [r for r in _pred_data.values()
                            if r.get("actual_revenue_cr") is None
                            and r.get("actual_eps") is None
                            and (r.get("predicted_revenue_cr") is not None or r.get("predicted_eps") is not None)]
                if _pending:
                    with st.expander(f"\U0001F514 Predictions awaiting results ({len(_pending)} queued)", expanded=False):
                        _pending_rows = []
                        for p in sorted(_pending, key=lambda x: (x.get("target_quarter_end", ""), x.get("symbol", "")), reverse=True)[:30]:
                            _pending_rows.append({
                                "Symbol": p.get("symbol", "?"),
                                "Quarter": p.get("target_quarter_end", "?"),
                                "Our Grade": p.get("result_grade", "?"),
                                "Pred Revenue (\u20B9cr)": p.get("predicted_revenue_cr"),
                                "Pred EPS": p.get("predicted_eps"),
                                "Confidence": f"{p.get('confidence', 0)}%",
                                "Source": p.get("financials_source", "?"),
                                "Status": "\u23F3 Awaiting company filing",
                            })
                        st.html(_rc_html_table(pd.DataFrame(_pending_rows)))
                        st.caption("Click 'Backfill actuals' above once these companies have reported.")
            except Exception:
                pass


    # ---- pre-announcement run-up scorecard (the actual trade) ----
    # Enter when the scan flags a stock, exit at the close of the last session
    # BEFORE the announcement. This grades our grades on that move.
    with st.expander("\U0001F4C8 Run-up scorecard: did flagged stocks rise before results?",
                     expanded=False):
        try:
            from predictions_log import backfill_runups, runup_scorecard
        except Exception as _e:
            backfill_runups = runup_scorecard = None  # type: ignore
            st.error(f"Run-up scorecard unavailable: {_e}")
        if runup_scorecard is not None:
            if st.button("\U0001F504 Grade run-ups (NSE dates + Yahoo prices)", key="rc_runup_bf"):
                _ru_prog = st.progress(0.0, text="Grading run-ups\u2026")

                def _ru_cb(done, total, _phase):
                    try:
                        _ru_prog.progress(min(1.0, done / max(1, total)),
                                          text=f"Run-ups {done}/{total} symbols")
                    except Exception:
                        pass
                try:
                    _att, _gr = backfill_runups(progress_cb=_ru_cb)
                    _ru_prog.empty()
                    st.success(f"Graded {_gr} of {_att} pending run-ups.")
                except Exception as _e:
                    _ru_prog.empty()
                    st.error(f"Run-up grading failed: {_e}")
            _ru = runup_scorecard()
            _ov = _ru.get("overall") or {}
            if not _ov.get("n"):
                st.info("No graded run-ups yet. Click **Grade run-ups** after announcements pass.")
            else:
                _r1, _r2, _r3 = st.columns(3)
                _r1.metric("Graded run-ups", _ov["n"])
                _r2.metric("Avg move vs Nifty",
                           f"{_ov['avg_excess_pct']:+.2f}%" if _ov.get("avg_excess_pct") is not None else "\u2013")
                _r3.metric("Beat Nifty", f"{_ov['hit_pct']:.0f}%" if _ov.get("hit_pct") is not None else "\u2013")
                _ru_fmt = {"avg_ret_pct": "{:+.2f}", "avg_excess_pct": "{:+.2f}", "hit_pct": "{:.0f}"}
                _ru_names = {"grade": "Our grade", "bucket": "Past run-up hit rate", "n": "N",
                             "avg_ret_pct": "Avg move %", "avg_excess_pct": "Avg vs Nifty %",
                             "hit_pct": "Beat Nifty %"}
                st.markdown("**By grade** \u2014 a useful score shows A+/A clearly above Avoid.")
                _g_df = pd.DataFrame(_ru.get("by_grade") or [])
                st.html(_rc_html_table(_g_df.rename(columns=_ru_names),
                                       fmt={_ru_names[k]: v for k, v in _ru_fmt.items()}))
                if _ru.get("by_past_runup"):
                    st.markdown("**By past run-up habit** (rows logged since this column was added)")
                    _p_df = pd.DataFrame(_ru["by_past_runup"])
                    st.html(_rc_html_table(_p_df.rename(columns=_ru_names),
                                           fmt={_ru_names[k]: v for k, v in _ru_fmt.items()}))
                st.caption(
                    "Move = scan-day close \u2192 close of the last session before the "
                    "announcement. Rows logged before announce dates were stored use "
                    "NSE's historical results dates. Not yet used in the Result Edge score."
                )


    # ---- Silent-vanish inspector: symbols that returned no forecast ----
    # Names like DMART used to disappear from the table without a trace when
    # Screener/MC/Yahoo all returned no history for them. We now persist those
    # cases so you can see WHY the forecast was skipped.
    _nd_count = int(_summary.get("no_data", 0) or 0)
    if _nd_count and no_data_rows is not None:
        with st.expander(
            f"\u26A0\uFE0F Missing-data symbols ({_nd_count}) \u2014 "
            f"forecast could not be produced",
            expanded=False,
        ):
            try:
                _nd = no_data_rows()
            except Exception as _e:
                _nd = []
                st.caption(f"Could not load no-data rows: {_e}")
            if _nd:
                _nd_df = pd.DataFrame(_nd)
                st.html(_rc_html_table(_nd_df))
                st.caption(
                    "These are symbols where **every** source in the "
                    "Screener \u2192 MoneyControl \u2192 Yahoo chain returned "
                    "nothing usable, so we could not build a forecast. Common "
                    "causes: source blocked by your network (check "
                    "reachability), thin listing history (new IPO), or "
                    "symbol name mismatch across sources. Fix the source and "
                    "click **Scan** again; a successful forecast will replace "
                    "the no-data row."
                )
            else:
                st.caption("No missing-data entries.")
    # MoneyControl is the default quarterly-financials source. Yahoo-only
    # history is often too thin and can materially under-grade names such as
    # INDIANB; users can still disable MC explicitly for a faster/legacy scan.

    st.divider()

    c1, c2, c3, c4, c5, c6, c7 = st.columns([1.2, 0.7, 0.7, 1.0, 1.0, 0.8, 0.9])
    with c1:
        _rc_universe = st.selectbox(
            "Universe",
            ["F&O universe", "Broad API clause (Chartink)",
             "Current shortlist (all sources)", "Custom (paste symbols)"],
            index=0,
            key="rc_universe",
            help=(
                "**F&O universe** = ~220 derivative-eligible NSE names (default).\n\n"
                "**Broad API clause (Chartink)** = fetch any universe from a Chartink "
                "scan clause (e.g. all stocks above ₹100cr market cap). Lets you scan "
                "beyond F&O.\n\n"
                "**Current shortlist** = symbols from your latest scored scan.\n\n"
                "**Custom** = paste your own list."
            ),
        )
    with c2:
        _rc_days = st.number_input(
            "Days ahead", min_value=1, max_value=60, value=15, step=1, key="rc_days"
        )
    with c3:
        _rc_workers = st.number_input(
            "Workers", min_value=2, max_value=32,
            value=int(getattr(config, "MAX_WORKERS", 16)), step=1, key="rc_workers",
        )
    with c4:
        _rc_yahoo_mode = st.selectbox(
            "Date coverage",
            ["never", "auto", "always"],
            index=1,
            key="rc_yahoo_mode_v2",
            help=(
                "**never** *(FAST)* = NSE calendar only. First scan "
                "takes 5–15s on the full F&O universe; subsequent scans <1s.\n\n"
                "**auto** *(default)* = NSE only, use Yahoo per-symbol as fallback when NSE "
                "returned <3 in-window matches. Adds ~1–2 min to first cold scan.\n\n"
                "**always** = also hit Yahoo for every symbol. Widest coverage but "
                "**very slow first scan** (3–6 min on 220 symbols)."
            ),
        )
    with c5:
        _rc_mc_mode = st.selectbox(
            "MoneyControl financials",
            ["never", "auto", "always"],
            index=2,
            key="rc_mc_mode_v2",
            help=(
                "Fetch quarterly Revenue / EPS from **MoneyControl** via its "
                "JSON endpoint. MC often has ~10 quarters vs Yahoo's 4\u20135; "
                "Screener typically has 12\u201320 quarters including Net "
                "Profit and is now tried **first**.\n\n"
                "Preference chain: **Screener \u2192 MoneyControl \u2192 Yahoo**. "
                "This dropdown only controls whether the MoneyControl step is "
                "attempted at all.\n\n"
                "**always** *(default)* = enable the MC step. Screener is "
                "still tried first; if Screener returned <5 quarters, MC is "
                "attempted before falling through to Yahoo. Prevents "
                "Yahoo-only under-grades such as INDIANB showing `C neutral`.\n\n"
                "**auto** = same as `always` for now (reserved for future "
                "'only-when-Screener-fails' heuristic).\n\n"
                "**never** = skip MC entirely and use Screener \u2192 Yahoo; "
                "faster, but can show weak grades when only thin Yahoo history "
                "is available."
            ),
        )
    with c6:
        # Keep this pinned on so the Results tab always includes same-day events.
        st.session_state["rc_include_today"] = True
        _rc_include_today = st.checkbox(
            "Include today",
            value=True,
            key="rc_include_today",
            disabled=True,
            help="Include stocks announcing today (Days = 0).",
        )
    with c7:
        _rc_run = st.button("\u25B6\uFE0F  Scan", type="primary", key="rc_run",
                            use_container_width=True)

    st.caption(
        "\U0001F4A1 **Src** is only the result-date source (NSE/Yahoo). "
        "**Fin Src** is the quarterly financials source (MoneyControl/Screener/Yahoo). "
        "Financial forecasts are cached for 12 hours; enable refresh below if old rows "
        "still show Yahoo even though Screener/MC is now reachable. "
        "If INDIANB shows `C neutral`, check that **MoneyControl financials** is `always`."
    )

    _rc_refresh_financials = st.checkbox(
        "\U0001F504 Refresh financial cache for this scan",
        value=False,
        key="rc_refresh_financials",
        help=(
            "Bypass the 12-hour per-symbol Results cache and recompute financials. "
            "Use this when Fin Src is stuck on Yahoo from an earlier failed scan, "
            "or after changing MoneyControl financials mode."
        ),
    )

    _rc_time_budget = st.number_input(
        "\u23F1\uFE0F Max financials time (seconds)",
        min_value=20, max_value=900, value=300, step=10, key="rc_time_budget",
        help=(
            "Hard cap on Phase 2 (financials). The scan ALWAYS returns within "
            "this time even if a data source is slow/blocked -- symbols that "
            "didn't finish are simply omitted (rescan to fill them). Lower this "
            "for large Broad-API universes; raise it if you want maximum coverage."
        ),
    )

    _rc_custom = ""
    if _rc_universe == "Custom (paste symbols)":
        _rc_custom = st.text_area(
            "NSE symbols (comma/space/newline separated)",
            value="",
            height=90,
            key="rc_custom",
        )

    if _rc_universe == "Broad API clause (Chartink)":
        _rc_clause = st.text_area(
            "Chartink scan clause",
            value=st.session_state.get("rc_api_clause", config.SCAN_CLAUSE),
            height=90,
            key="rc_api_clause",
            help=(
                "A Chartink scan clause defining the universe to fetch. The default "
                "comes from config.SCAN_CLAUSE. Click **Fetch broad list** to pull the "
                "matching symbols, then click **Scan** to build the results calendar "
                "for them. The fetched list is shared with the sidebar Broad API clause."
            ),
        )
        _fc1, _fc2 = st.columns([1, 3])
        with _fc1:
            _rc_fetch_broad = st.button(
                "\U0001F4E1 Fetch broad list", key="rc_fetch_broad",
                use_container_width=True,
            )
        if _rc_fetch_broad:
            if not (_rc_clause or "").strip():
                st.warning("Enter a Chartink scan clause first.")
            else:
                with st.spinner("Querying Chartink API\u2026"):
                    try:
                        _api_syms = fetch_chartink_symbols(_rc_clause)
                        if config.EXCLUDE_NON_EQUITY:
                            _api_syms = filter_equities(_api_syms)
                        _store_chartink_api_symbols(_api_syms)
                        st.success(f"\u2705 {len(_api_syms)} symbols fetched. Now click \u25B6\uFE0F Scan.")
                    except Exception as _e:
                        st.error(f"API fetch failed: {_e}")
        _cached_api = _chartink_api_union()
        with _fc2:
            if _cached_api:
                st.caption(f"Broad list cached: **{len(_cached_api)}** symbols ready to scan.")
            else:
                st.caption("No broad list cached yet \u2014 fetch one above before scanning.")

    if _rc_run:
        if _rc_universe == "F&O universe":
            _syms = sorted(FNO_SYMBOLS)
        elif _rc_universe == "Broad API clause (Chartink)":
            _syms = _chartink_api_union()
        elif _rc_universe == "Current shortlist (all sources)":
            _syms = []
            for _srclist in st.session_state.get("scored_by_source", {}).values():
                for _s in _srclist:
                    _syms.append(getattr(_s, "symbol", None) or _s.get("symbol"))
            _syms = [s for s in _syms if s]
            if not _syms:
                for _k in ("chartink_url_symbols", "api_symbols", "broad_api_symbols"):
                    _syms.extend(st.session_state.get(_k, []) or [])
        else:
            _syms = [t.strip().upper() for t in re.split(r"[\s,;]+", _rc_custom) if t.strip()]

        _syms = sorted(set(_syms))
        if not _syms:
            if _rc_universe == "Broad API clause (Chartink)":
                st.warning(
                    "No broad list to scan. Enter a Chartink scan clause and click "
                    "**\U0001F4E1 Fetch broad list** first, then click **\u25B6\uFE0F Scan**."
                )
            else:
                st.warning("No symbols to scan. Fetch a shortlist or paste custom symbols.")
        else:
            # NOTE: We used to importlib.reload() screener_client /
            # moneycontrol_client / predictions_log / forecast_models here on
            # every scan so long-running Streamlit sessions would pick up code
            # edits. That was DANGEROUS: (1) it wiped the in-memory caches on
            # those modules on every Results scan (making the scan slow every
            # time), and (2) if worker threads from a previous scan were still
            # alive when reload happened, class-identity mismatches could hang
            # the tab (which is exactly the "select universe -> click scan ->
            # stuck" symptom the user reported).
            #
            # For code changes just restart Streamlit. The results_calendar
            # reload below is kept only because its public entry point is
            # rebound to a local name (`upcoming_results`) right after.
            import results_calendar as _rc_mod
            upcoming_results = _rc_mod.upcoming_results
            from nse_calendar import refresh_nse_calendar
            import time as _rc_time
            _rc_t0 = _rc_time.perf_counter()
            with st.spinner("Refreshing official NSE event calendar..."):
                try:
                    _nse_map = refresh_nse_calendar(force=True)
                    st.caption(f"NSE calendar: {len(_nse_map)} upcoming results events loaded "
                               f"in {_rc_time.perf_counter() - _rc_t0:.1f}s.")
                except Exception as _e:
                    st.caption(f"NSE calendar unavailable ({_e}); date coverage may be incomplete.")
            _rc_scan_t0 = _rc_time.perf_counter()
            _prog = st.progress(0.0, text=f"Starting scan of {len(_syms)} symbols...")
            def _cb(done, total, phase="", _p=_prog, _t0=_rc_scan_t0):
                try:
                    _el = _rc_time.perf_counter() - _t0
                    _p.progress(min(1.0, done / max(1, total)),
                                text=f"{phase} \u2014 {done}/{total} \u00b7 {_el:.0f}s elapsed")
                except Exception:
                    pass
            _df = upcoming_results(
                _syms,
                days_ahead=int(_rc_days),
                include_today=bool(_rc_include_today),
                max_workers=int(_rc_workers),
                progress_cb=_cb,
                use_yahoo_dates=str(_rc_yahoo_mode),
                use_moneycontrol=str(_rc_mc_mode),
                refresh_financials=bool(_rc_refresh_financials),
                phase2_timeout_s=float(_rc_time_budget),
            )
            _prog.empty()
            st.session_state["results_calendar_df"] = _df
            st.session_state["results_calendar_meta"] = {
                "universe": _rc_universe,
                "n_scanned": len(_syms),
                "scan_elapsed_s": round(_rc_time.perf_counter() - _rc_scan_t0, 1),
                "days_ahead": int(_rc_days),
                "include_today": bool(_rc_include_today),
                "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                # Settings this table was generated with -- used to warn if the
                # user later changes controls without re-scanning (stale table).
                "date_mode": "nse-only",
                "mc_mode": str(_rc_mc_mode),
                "refresh_financials": bool(_rc_refresh_financials),
                # Phase diagnostics -- surfaced in the empty-state banner so the
                # user can tell "off-season, no dates" apart from "Phase 2 hung
                # on the corporate proxy" (which used to look identical).
                "phase1_in_window": int(getattr(_df, "attrs", {}).get("phase1_in_window", 0)),
                "phase2_completed": int(getattr(_df, "attrs", {}).get("phase2_completed", 0)),
                "phase2_timed_out": bool(getattr(_df, "attrs", {}).get("phase2_timed_out", False)),
                "nse_map_size":     int(getattr(_df, "attrs", {}).get("nse_map_size", 0)),
            }

    _df = st.session_state.get("results_calendar_df")
    _meta = st.session_state.get("results_calendar_meta")
    if _df is None:
        st.info("Choose a universe and click **Scan results calendar** to begin.")
    elif _df.empty:
        _p1 = int((_meta or {}).get("phase1_in_window", 0))
        _p2ok = int((_meta or {}).get("phase2_completed", 0))
        _p2to = bool((_meta or {}).get("phase2_timed_out", False))
        _nsz = int((_meta or {}).get("nse_map_size", 0))
        if _p1 > 0:
            # Real cause: Phase 1 found N in-window symbols but Phase 2 produced
            # zero usable rows (financials source hung / timed out). This used
            # to be reported as "no results scheduled" -- misleading on a
            # corporate proxy where Yahoo/MC often hangs past the budget.
            st.error(
                f"Found **{_p1}** in-window symbols in the NSE calendar for "
                f"**{(_meta or {}).get('universe','?')}**, but the financials "
                f"phase produced 0 rows "
                f"(completed: {_p2ok}, timed out: {_p2to}). "
                "This usually means Yahoo/MoneyControl/Screener are unreachable "
                "or slow behind a corporate proxy. Try:\n\n"
                "- Increase **Phase 2 time budget** in Advanced (e.g. 600s).\n"
                "- Set **MoneyControl** and **Screener** modes to *off* to skip "
                "sources that are being blocked.\n"
                "- Shrink the universe (e.g. paste 5-10 symbols) for a quick test.\n"
                "- Re-run \u2014 second run reuses the 12h forecast cache and is much faster."
            )
        else:
            st.warning(
                f"No stocks in **{(_meta or {}).get('universe','?')}** are "
                f"scheduled to announce results in the next "
                f"{(_meta or {}).get('days_ahead','?')} days "
                f"(NSE calendar has {_nsz} upcoming events, none match this "
                "universe). Try widening the window or picking a broader universe."
            )
    else:
        _nse_ct = int((_df["Src"] == "NSE").sum()) if "Src" in _df.columns else 0
        _mc_ct = int((_df["Fin Src"] == "MoneyControl").sum()) if "Fin Src" in _df.columns else 0
        _scr_ct = int((_df["Fin Src"] == "Screener").sum()) if "Fin Src" in _df.columns else 0
        _flagged = int((_df["Flags"].astype(str) != "").sum()) if "Flags" in _df.columns else 0
        _today_ct = int(getattr(_df, "attrs", {}).get("n_today", 0) or 0)
        st.success(
            f"Found **{len(_df)}** upcoming results (universe: {_meta['universe']}, "
            f"scanned {_meta['n_scanned']} symbols, window {_meta['days_ahead']}d, "
            f"include today: {'yes' if (_meta or {}).get('include_today', True) else 'no'}, "
            f"generated {_meta['generated_at']}"
            + (f", took {_meta['scan_elapsed_s']}s" if _meta.get("scan_elapsed_s") is not None else "")
            + ") \u2014 "
            f"dates: {_nse_ct} NSE \u00B7 "
            f"financials: {_mc_ct} MoneyControl / {_scr_ct} Screener \u00B7 "
            f"today rows: {_today_ct} \u00B7 "
            f"flagged rows: {_flagged}."
        )
        # Same-day announcements get their own callout so they are never missed
        # (they sort first, but on a 100-row table that is easy to scroll past).
        try:
            _today_label = datetime.now().strftime("%Y-%m-%d")
            _today_mask = pd.to_numeric(_df.get("Days"), errors="coerce") == 0
            _today_df = _df[_today_mask] if "Days" in _df.columns else _df.iloc[0:0]
            if not _today_df.empty:
                _tnames = ", ".join(str(s) for s in _today_df["Symbol"].tolist()[:15])
                _more = "" if len(_today_df) <= 15 else f" (+{len(_today_df) - 15} more)"
                st.info(
                    f"\U0001F534 **Announcing TODAY ({_today_label}) \u2014 "
                    f"{len(_today_df)} stock(s):** {_tnames}{_more}. "
                    "Expect elevated volatility; avoid fresh entries into the print."
                )
            else:
                if _today_ct == 0:
                    st.warning(
                        f"No same-day results are currently returned by the NSE calendar ({_today_label}). "
                        "The scan window includes today, but the source feed has zero rows for today right now."
                    )
                else:
                    st.caption(
                        f"No stocks in this table announce today ({_today_label}); "
                        "same-day events are always included in the scan window."
                    )
        except Exception:
            pass

        # Partial-completion notice: if Phase 2 timed out, some rows are
        # date-only stubs (no financials / forecast). Tell the user rather
        # than silently showing blanks in the fundamentals columns.
        _p1 = int((_meta or {}).get("phase1_in_window", 0))
        _p2ok = int((_meta or {}).get("phase2_completed", 0))
        _p2to = bool((_meta or {}).get("phase2_timed_out", False))
        if _p2to and _p2ok < _p1:
            st.warning(
                f"\u23F1\uFE0F Phase 2 time budget exhausted \u2014 "
                f"{_p2ok}/{_p1} symbols got full financials; the remaining "
                f"{_p1 - _p2ok} are shown as **date-only** rows (Fin Src / "
                "Revenue / EPS / Grade columns will be blank). Increase the "
                "**Phase 2 time budget** in Advanced, lower **Workers**, or shrink "
                "the universe for a quick test."
            )
        st.caption(
            "\u2699\uFE0F Generated with \u2014 "
            f"Date coverage: **{(_meta or {}).get('date_mode','nse-only')}** \u00B7 "
            f"MoneyControl financials: **{(_meta or {}).get('mc_mode','?')}** \u00B7 "
            f"Refresh cache: **{'on' if (_meta or {}).get('refresh_financials') else 'off'}**."
        )

        # Warn if the current control selections differ from what produced the
        # displayed table -- prevents drawing conclusions from a stale scan
        # (e.g. reading a Yahoo-only INDIANB row after switching MC to always).
        _cur = {
            "date_mode": "nse-only",
            "mc_mode": str(_rc_mc_mode),
            "refresh_financials": bool(_rc_refresh_financials),
            "universe": _rc_universe,
            "days_ahead": int(_rc_days),
            "include_today": bool(_rc_include_today),
        }
        _diffs = []
        if (_meta or {}).get("universe") != _cur["universe"]:
            _diffs.append(f"universe ({(_meta or {}).get('universe')} \u2192 {_cur['universe']})")
        if (_meta or {}).get("days_ahead") != _cur["days_ahead"]:
            _diffs.append(f"window ({(_meta or {}).get('days_ahead')}d \u2192 {_cur['days_ahead']}d)")
        if bool((_meta or {}).get("include_today", True)) != _cur["include_today"]:
            _old = "on" if bool((_meta or {}).get("include_today", True)) else "off"
            _new = "on" if _cur["include_today"] else "off"
            _diffs.append(f"include today ({_old} \u2192 {_new})")
        if (_meta or {}).get("date_mode") != _cur["date_mode"]:
            _diffs.append(f"date coverage ({(_meta or {}).get('date_mode')} \u2192 {_cur['date_mode']})")
        if (_meta or {}).get("mc_mode") != _cur["mc_mode"]:
            _diffs.append(f"MoneyControl ({(_meta or {}).get('mc_mode')} \u2192 {_cur['mc_mode']})")
        if bool((_meta or {}).get("refresh_financials")) != _cur["refresh_financials"]:
            _diffs.append("refresh cache")
        if _diffs:
            st.warning(
                "\u26A0\uFE0F The table below was generated with different settings than "
                "currently selected: " + ", ".join(_diffs) +
                ". Click **\u25B6\uFE0F Scan** to recompute with the new settings."
            )

        if "Result Edge" in _df.columns:
            _edge_df = _df.copy()
            _edge_df["Result Edge"] = pd.to_numeric(_edge_df["Result Edge"], errors="coerce")
            _leaders = (_edge_df.dropna(subset=["Result Edge"])
                        .sort_values(["Result Edge", "Confidence"], ascending=[False, False])
                        .head(5))
            if not _leaders.empty:
                _names = ", ".join(
                    f"{row['Symbol']} ({int(row['Result Edge'])})"
                    for _, row in _leaders.iterrows()
                )
                st.info(
                    f"\U0001F3AF **Pre-result watchlist:** {_names}. "
                    "Treat this as a research shortlist only; confirm chart setup, "
                    "liquidity, market regime, and position risk before any trade."
                )

        def _colour_growth(v):
            try:
                x = float(v)
            except Exception:
                return ""
            if x >= 15:
                return "background-color:#c8e6c9;color:#1b5e20;font-weight:600;"
            if x >= 5:
                return "background-color:#e8f5e9;color:#2e7d32;"
            if x <= -15:
                return "background-color:#ffcdd2;color:#b71c1c;font-weight:600;"
            if x <= -5:
                return "background-color:#ffebee;color:#c62828;"
            return ""

        def _colour_conf(v):
            try:
                x = int(v)
            except Exception:
                return ""
            if x >= 70:
                return "background-color:#c8e6c9;color:#1b5e20;font-weight:600;"
            if x >= 40:
                return "background-color:#fff9c4;color:#795548;"
            return "background-color:#ffcdd2;color:#b71c1c;"

        def _colour_edge(v):
            try:
                x = int(v)
            except Exception:
                return ""
            if x >= 80:
                return "background-color:#1b5e20;color:white;font-weight:700;"
            if x >= 70:
                return "background-color:#c8e6c9;color:#1b5e20;font-weight:700;"
            if x >= 60:
                return "background-color:#fff9c4;color:#795548;font-weight:600;"
            if x >= 50:
                return "background-color:#ffe0b2;color:#e65100;"
            return "background-color:#ffcdd2;color:#b71c1c;"

        def _colour_grade(v):
            s = str(v or "")
            if s.startswith("A+"):
                return "background-color:#1b5e20;color:white;font-weight:700;"
            if s.startswith("A "):
                return "background-color:#c8e6c9;color:#1b5e20;font-weight:700;"
            if s.startswith("B"):
                return "background-color:#fff9c4;color:#795548;font-weight:600;"
            if s.startswith("C"):
                return "background-color:#ffe0b2;color:#e65100;"
            if s.startswith("\u2014"):
                return "background-color:#eceff1;color:#455a64;"
            return "background-color:#ffcdd2;color:#b71c1c;"

        def _colour_src(v):
            if v == "NSE":
                return "background-color:#e3f2fd;color:#0d47a1;font-weight:600;"
            if v == "Yahoo":
                return "background-color:#fff3e0;color:#e65100;"
            return ""

        def _colour_fin_src(v):
            if v == "Screener":
                return "background-color:#e3f2fd;color:#0d47a1;font-weight:600;"
            if v == "Yahoo":
                return "background-color:#fff3e0;color:#e65100;"
            return ""

        def _colour_basis(v):
            if v == "mape":
                return "background-color:#c8e6c9;color:#1b5e20;font-weight:600;"
            if v == "backtest":
                return "background-color:#dcedc8;color:#33691e;font-weight:600;"
            if v == "blended":
                return "background-color:#fff9c4;color:#795548;"
            return "background-color:#eceff1;color:#455a64;"

        def _colour_flags(v):
            if not v:
                return ""
            return "background-color:#ffcdd2;color:#b71c1c;font-weight:600;"

        def _colour_models(v):
            try:
                s = str(v) if v else ""
                # Supports both "a+b+c" (legacy) and "a 0.40 / b 0.35" (weighted).
                n = len([p for p in (s.split("/") if "/" in s else s.split("+")) if p.strip()])
            except Exception:
                n = 0
            if n >= 3:
                return "background-color:#c8e6c9;color:#1b5e20;font-weight:600;"
            if n == 2:
                return "background-color:#fff9c4;color:#795548;"
            if n == 1:
                return "background-color:#ffe0b2;color:#e65100;"
            return ""

        def _colour_qtrs(v):
            try:
                n = int(v)
            except Exception:
                return ""
            if n >= 12:
                return "background-color:#c8e6c9;color:#1b5e20;font-weight:600;"
            if n >= 6:
                return "background-color:#fff9c4;color:#795548;"
            return "background-color:#ffcdd2;color:#b71c1c;"

        def _colour_when(v):
            s = str(v or "")
            if "Today" in s:
                return "background-color:#b71c1c;color:white;font-weight:700;"
            if s == "Tomorrow":
                return "background-color:#ffe0b2;color:#e65100;font-weight:600;"
            return ""

        def _style_if_present(styler, func, cols):
            present = [c for c in cols if c in styler.data.columns]
            if not present:
                return styler
            return styler.map(func, subset=present)

        def _tv_url(sym: str) -> str:
            from urllib.parse import quote
            s = str(sym or "").strip().upper().replace(".NS", "")
            return "https://www.tradingview.com/chart/?symbol=" + quote(f"NSE:{s}", safe="")

        # ---- filter presets (on_click callbacks run before the rerun) ----
        def _rc_apply_preset(kind: str):
            if kind == "excellent":
                st.session_state["rc_flt_edge"] = 0
                st.session_state["rc_flt_conf"] = 75
                st.session_state["rc_flt_days"] = int(_rc_days)
                st.session_state["rc_flt_grades"] = ["A+"]
                st.session_state["rc_flt_hide_yh"] = True
                st.session_state["rc_flt_thin"] = True
                st.session_state["rc_flt_flagged"] = True
            else:
                st.session_state["rc_flt_edge"] = 0
                st.session_state["rc_flt_conf"] = 0
                st.session_state["rc_flt_days"] = int(_rc_days)
                st.session_state["rc_flt_grades"] = []
                st.session_state["rc_flt_hide_yh"] = False
                st.session_state["rc_flt_thin"] = False
                st.session_state["rc_flt_flagged"] = False

        _pb1, _pb2, _pb3 = st.columns([1.3, 1, 3])
        _pb1.button(
            "\u2B50 Excellent only", key="rc_preset_excellent", use_container_width=True,
            on_click=_rc_apply_preset, args=("excellent",),
            help="A+ grade only, confidence >= 75, no Yahoo-only financials, "
                 ">= 5 quarters of history, and no STALE/ONE-OFF/BREAK flags.",
        )
        _pb2.button(
            "\u21BA Reset filters", key="rc_preset_reset", use_container_width=True,
            on_click=_rc_apply_preset, args=("reset",),
        )

        # ---- at-a-glance summary of the best names ----
        try:
            _gr = _df["Result Grade"].astype(str)
            _days_num = pd.to_numeric(_df["Days"], errors="coerce")
            _is_aplus = _gr.str.startswith("A+")
            _is_a = _gr.str.startswith("A ")
            _soon_mask = (_days_num >= 0) & (_days_num <= 7)
            _sm1, _sm2, _sm3 = st.columns(3)
            _sm1.metric("A+ (excellent) total", int(_is_aplus.sum()))
            _sm2.metric("A+ reporting in 7 days", int((_is_aplus & _soon_mask).sum()))
            _sm3.metric("A reporting in 7 days", int((_is_a & _soon_mask).sum()))
            _soon = _df[_is_aplus & _soon_mask].sort_values("Days")
            if not _soon.empty:
                st.success(
                    "Excellent names reporting soon: "
                    + ", ".join(f"**{s}** ({int(d)}d)" for s, d in zip(_soon["Symbol"], _soon["Days"]))
                )
        except Exception:
            pass

        # ---- A+ deep-dive: company info + fundamental + technical analysis ----
        with st.expander("\U0001F3AF A+ deep-dive: fundamental + technical analysis", expanded=False):
            _ap_picks = a_plus_analysis.a_plus_symbols(_df)
            st.caption(f"{len(_ap_picks)} A+ stock(s) in the current calendar.")
            if st.button("Analyse A+ stocks", key="ap_run_btn",
                         disabled=_ap_picks.empty, use_container_width=True):
                with st.spinner("Fetching company info, fundamentals and prices..."):
                    st.session_state["ap_analysis_df"] = a_plus_analysis.analyze_a_plus(_df)
            _ap_out = st.session_state.get("ap_analysis_df")
            if isinstance(_ap_out, pd.DataFrame) and not _ap_out.empty:
                st.html(_rc_html_table(
                    _ap_out,
                    links={"Symbol": lambda s: ("https://www.tradingview.com/chart/?symbol="
                                                f"NSE:{s}&interval=D")},
                ))
                _aw = getattr(config, "A_PLUS_WEIGHTS", {"tech": 0.55, "fund": 0.30, "hold": 0.15})
                st.caption(f"Overall = {_aw['tech'] * 100:.0f}% technical + {_aw['fund'] * 100:.0f}% fundamental "
                           f"+ {_aw['hold'] * 100:.0f}% shareholding (promoter / FII / DII trend over 4 quarters; "
                           "source: Screener.in). Stop/Target use ATR multipliers from config. Decision support only.")

        # ---- quick filters ----------------------------------------------
        with st.expander("\U0001F50D Quick filters", expanded=False):
            _fc1, _fc2, _fc3 = st.columns(3)
            with _fc1:
                _flt_min_edge = st.slider(
                    "Min Result Edge", 0, 100, 0, 5, key="rc_flt_edge",
                    help="Hide rows below this pre-result opportunity score.",
                )
                _flt_min_conf = st.slider(
                    "Min Confidence", 0, 100, 0, 5, key="rc_flt_conf",
                    help="Hide rows whose projection confidence is below this.",
                )
            with _fc2:
                _flt_max_days = st.slider(
                    "Max days to result", 0, int(_rc_days), int(_rc_days), 1,
                    key="rc_flt_days",
                    help="Only show results announcing within this many days.",
                )
                _flt_grades = st.multiselect(
                    "Grades", ["A+", "A", "B", "C", "Avoid", "Ungraded"],
                    default=[], key="rc_flt_grades",
                    help="Show only these grade buckets (empty = all).",
                )
            with _fc3:
                _flt_hide_yahoo = st.checkbox(
                    "Hide Yahoo-only financials", value=False, key="rc_flt_hide_yh",
                    help="Drop rows whose Fin Src is Yahoo (thin history).",
                )
                _flt_hide_thin = st.checkbox(
                    "Exclude thin history (<5 qtrs)", value=False, key="rc_flt_thin",
                )
                _flt_hide_flagged = st.checkbox(
                    "Hide flagged rows (STALE/ONE-OFF/BREAK)", value=False,
                    key="rc_flt_flagged",
                )

        _fdf = _df.copy()
        _n_before = len(_fdf)
        try:
            if "Result Edge" in _fdf.columns and _flt_min_edge > 0:
                _fdf = _fdf[pd.to_numeric(_fdf["Result Edge"], errors="coerce").fillna(0) >= _flt_min_edge]
            if "Confidence" in _fdf.columns and _flt_min_conf > 0:
                _fdf = _fdf[pd.to_numeric(_fdf["Confidence"], errors="coerce").fillna(0) >= _flt_min_conf]
            if "Days" in _fdf.columns and _flt_max_days < int(_rc_days):
                _fdf = _fdf[pd.to_numeric(_fdf["Days"], errors="coerce").fillna(9999) <= _flt_max_days]
            if _flt_grades and "Result Grade" in _fdf.columns:
                def _grade_bucket(g: str) -> str:
                    s = str(g or "")
                    if s.startswith("A+"):
                        return "A+"
                    if s.startswith("A "):
                        return "A"
                    if s.startswith("B"):
                        return "B"
                    if s.startswith("C"):
                        return "C"
                    if s.startswith("\u2014"):
                        return "Ungraded"
                    return "Avoid"
                _fdf = _fdf[_fdf["Result Grade"].map(_grade_bucket).isin(_flt_grades)]
            if _flt_hide_yahoo and "Fin Src" in _fdf.columns:
                _fdf = _fdf[_fdf["Fin Src"] != "Yahoo"]
            if _flt_hide_thin and "Qtrs" in _fdf.columns:
                _fdf = _fdf[pd.to_numeric(_fdf["Qtrs"], errors="coerce").fillna(0) >= 5]
            if _flt_hide_flagged and "Flags" in _fdf.columns:
                _fdf = _fdf[_fdf["Flags"].astype(str).str.strip() == ""]
        except Exception as _fe:
            st.warning(f"Filter error ({_fe}); showing unfiltered table.")
            _fdf = _df.copy()

        if len(_fdf) != _n_before:
            st.caption(f"Showing **{len(_fdf)}** of {_n_before} rows after filters.")

        _view_df = _fdf.copy()
        if "Symbol" in _view_df.columns:
            _view_df.insert(1, "TV", _view_df["Symbol"].map(_tv_url))
        # Short "Why" column: the three strongest reasons instead of a long list.
        if "Edge Reasons" in _view_df.columns:
            _view_df["Why"] = _view_df["Edge Reasons"].fillna("").map(
                lambda s: " \u00b7 ".join([x.strip() for x in str(s).split(";") if x.strip()][:3])
            )
        _display_cols = [
            "Symbol", "TV", "Announce", "When", "Days",
            "Result Edge", "Result Grade", "Why",
            "Fin Src", "Basis", "Qtrs",
            "Prev Revenue (₹cr)", "Prev EPS",
            "YoY Rev %", "YoY EPS %",
            "Pred Revenue (₹cr)", "Pred Rev Growth %",
            "Pred EPS", "Pred EPS Growth %",
            "Beat Rate %", "20d Move %", "Sector Score",
            "Past Run-up %", "Run-up Hit %",
            "Confidence", "Conf Basis", "Backtest MAPE %", "Skill vs Naive %",
            "Flags", "Note",
        ]
        _view_df = _view_df[[c for c in _display_cols if c in _view_df.columns]]

        _fmt = {
            "Prev Revenue (\u20B9cr)": "{:,.2f}",
            "Prev EPS": "{:,.2f}",
            "YoY Rev %": "{:+.1f}",
            "YoY EPS %": "{:+.1f}",
            "Pred Revenue (\u20B9cr)": "{:,.2f}",
            "Pred Rev Growth %": "{:+.1f}",
            "Pred EPS": "{:,.2f}",
            "Pred EPS Growth %": "{:+.1f}",
            "Result Edge": "{:.0f}",
            "MAPE %": "{:.1f}",
            "Backtest MAPE %": "{:.1f}",
            "Naive MAPE %": "{:.1f}",
            "Skill vs Naive %": "{:+.0f}",
            "Band Hit %": "{:.0f}",
            "Dir Hit %": "{:.0f}",
            "Bias %": "{:+.1f}",
            "Beat Rate %": "{:.0f}",
            "20d Move %": "{:+.1f}",
            "Sector Score": "{:.0f}",
            "Past Run-up %": "{:+.1f}",
            "Run-up Hit %": "{:.0f}",
        }
        _rc_colour = {
            "YoY Rev %": _colour_growth, "YoY EPS %": _colour_growth,
            "Pred Rev Growth %": _colour_growth, "Pred EPS Growth %": _colour_growth,
            "Result Edge": _colour_edge, "Result Grade": _colour_grade,
            "When": _colour_when, "Confidence": _colour_conf,
            "Conf Basis": _colour_basis, "Fin Src": _colour_fin_src,
            "Qtrs": _colour_qtrs, "Flags": _colour_flags,
        }
        # Static HTML (no inner scroll box) so the page scrolls over the table.
        st.html(_rc_html_table(_view_df, fmt=_fmt, colour=_rc_colour,
                               links={"TV": "Chart"}))


        st.download_button(
            "\u2B07\uFE0F Download CSV",
            _df.to_csv(index=False).encode("utf-8"),
            file_name=f"results_calendar_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
            mime="text/csv",
            key="rc_dl",
        )

        # ---- forecast backtest quality ----------------------------------
        # Every row above ships a projection; this panel answers the only
        # question that matters about it: "does the model actually beat doing
        # nothing?" Skill is measured walk-forward against the naive
        # 'same quarter last year' baseline on each symbol's own history.
        with st.expander("\U0001F9EA Forecast backtest (walk-forward quality)", expanded=False):
            _bt_cols = ["Symbol", "Qtrs", "BT Folds", "Backtest MAPE %",
                        "Naive MAPE %", "Skill vs Naive %", "Band Hit %",
                        "Dir Hit %", "Bias %", "Confidence", "Conf Basis"]
            _have_bt = [c for c in _bt_cols if c in _df.columns]
            if "Skill vs Naive %" not in _df.columns:
                st.info(
                    "This table was produced before the backtest upgrade. "
                    "Re-run **\u25B6\uFE0F Scan** with *Refresh financial cache* "
                    "ticked to populate skill/bias/band metrics."
                )
            else:
                _bt = _df[_have_bt].copy()
                for _c in ("BT Folds", "Backtest MAPE %", "Naive MAPE %",
                           "Skill vs Naive %", "Band Hit %", "Dir Hit %", "Bias %"):
                    if _c in _bt.columns:
                        _bt[_c] = pd.to_numeric(_bt[_c], errors="coerce")

                _scored = _bt.dropna(subset=["Skill vs Naive %"])
                _scored = _scored[_scored["BT Folds"].fillna(0) >= 3]

                if _scored.empty:
                    st.warning(
                        "No symbol has \u22653 scoreable backtest folds yet \u2014 "
                        "the histories are too short (need \u22658 quarters). "
                        "Projections in the table above are unvalidated; treat "
                        "them as weak evidence."
                    )
                else:
                    _m1, _m2, _m3, _m4, _m5 = st.columns(5)
                    _beat = int((_scored["Skill vs Naive %"] > 0).sum())
                    _m1.metric("Symbols backtested", f"{len(_scored)}")
                    _m2.metric(
                        "Beat naive baseline",
                        f"{_beat}/{len(_scored)}",
                        f"{_beat / len(_scored) * 100:.0f}%",
                    )
                    _m3.metric("Median skill", f"{_scored['Skill vs Naive %'].median():.0f}%",
                               help="100 \u00D7 (1 \u2212 ensemble MAPE / naive MAPE). >0 = the model adds value.")
                    _m4.metric("Median ensemble MAPE",
                               f"{_scored['Backtest MAPE %'].median():.1f}%")
                    _bandmed = _scored["Band Hit %"].median()
                    _m5.metric("Median band hit", f"{_bandmed:.0f}%",
                               f"{_bandmed - 68:+.0f} vs 68% target",
                               help="A \u00B11\u03C3 band should contain the actual ~68% of the time. "
                                    "Much lower = intervals are too narrow (false precision); "
                                    "much higher = too wide to be useful.")

                    _biasmed = _scored["Bias %"].median()
                    if abs(_biasmed) >= 10:
                        st.warning(
                            f"\u26A0\uFE0F Median bias **{_biasmed:+.1f}%** \u2014 the models "
                            f"systematically **{'over' if _biasmed > 0 else 'under'}-forecast** "
                            "this universe. Discount the projected growth accordingly."
                        )

                    _bt_only_skilled = st.checkbox(
                        "Show only symbols that beat the naive baseline",
                        value=False, key="rc_bt_only_skilled",
                    )
                    _bt_view = _scored[_scored["Skill vs Naive %"] > 0] if _bt_only_skilled else _scored
                    _bt_view = _bt_view.sort_values("Skill vs Naive %", ascending=False)

                    def _colour_skill(v):
                        try:
                            x = float(v)
                        except Exception:
                            return ""
                        if x >= 30:
                            return "background-color:#1b5e20;color:white;font-weight:700;"
                        if x >= 10:
                            return "background-color:#c8e6c9;color:#1b5e20;font-weight:600;"
                        if x > 0:
                            return "background-color:#fff9c4;color:#795548;"
                        return "background-color:#ffcdd2;color:#b71c1c;font-weight:600;"

                    def _colour_bias(v):
                        try:
                            x = abs(float(v))
                        except Exception:
                            return ""
                        if x >= 15:
                            return "background-color:#ffcdd2;color:#b71c1c;font-weight:600;"
                        if x >= 7:
                            return "background-color:#fff9c4;color:#795548;"
                        return "background-color:#e8f5e9;color:#2e7d32;"

                    def _colour_band(v):
                        try:
                            x = float(v)
                        except Exception:
                            return ""
                        # Well-calibrated ~68%; punish narrow bands hardest.
                        if 55 <= x <= 85:
                            return "background-color:#c8e6c9;color:#1b5e20;font-weight:600;"
                        if x < 40:
                            return "background-color:#ffcdd2;color:#b71c1c;"
                        return "background-color:#fff9c4;color:#795548;"

                    st.html(_rc_html_table(
                        _bt_view,
                        fmt={
                            "Backtest MAPE %": "{:.1f}", "Naive MAPE %": "{:.1f}",
                            "Skill vs Naive %": "{:+.0f}", "Band Hit %": "{:.0f}",
                            "Dir Hit %": "{:.0f}", "Bias %": "{:+.1f}",
                            "BT Folds": "{:.0f}",
                        },
                        colour={
                            "Skill vs Naive %": _colour_skill, "Bias %": _colour_bias,
                            "Band Hit %": _colour_band, "Confidence": _colour_conf,
                            "Conf Basis": _colour_basis,
                        },
                    ))

                    st.download_button(
                        "\u2B07\uFE0F Download backtest CSV",
                        _bt_view.to_csv(index=False).encode("utf-8"),
                        file_name=f"results_backtest_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
                        mime="text/csv",
                        key="rc_bt_dl",
                    )

                # ---- per-symbol fold-by-fold drill-down ------------------
                st.markdown("---")
                st.caption(
                    "**Fold-by-fold detail** \u2014 replays the forecast on past "
                    "quarters, hiding each actual and re-fitting on older data only."
                )
                _bt_syms = _df["Symbol"].astype(str).tolist()
                _bt_pick = st.selectbox(
                    "Symbol", _bt_syms, key="rc_bt_symbol",
                    help="Re-runs the walk-forward backtest on this symbol's quarterly revenue.",
                )
                if st.button("\U0001F50E Run fold detail", key="rc_bt_run"):
                    try:
                        import results_calendar as _rcm
                        import forecast_models as _fm
                        with st.spinner(f"Backtesting {_bt_pick}\u2026"):
                            _revs, _eps, _pqe, _src, _np = _rcm._load_history(_bt_pick)
                            _rep = _fm.backtest_report(_revs) if _revs else None
                        if not _revs:
                            st.error(
                                f"No quarterly history available for **{_bt_pick}** "
                                "(Screener/MoneyControl returned nothing)."
                            )
                        elif not _rep or not _rep.get("folds"):
                            st.warning(
                                f"**{_bt_pick}** has only {len([x for x in _revs if x is not None])} "
                                "usable quarters \u2014 at least 8 are needed to score a fold."
                            )
                        else:
                            _c1, _c2, _c3, _c4 = st.columns(4)
                            _c1.metric("Ensemble MAPE", f"{_rep['ensemble_mape'] or 0:.1f}%")
                            _c2.metric("Naive MAPE", f"{_rep['naive_mape'] or 0:.1f}%")
                            _sk = _rep.get("skill_pct")
                            _c3.metric("Skill", f"{_sk:+.0f}%" if _sk is not None else "\u2013",
                                       "beats naive" if (_sk or 0) > 0 else "no edge")
                            _c4.metric("Source", _src or "?")

                            _fold_rows = []
                            for _f in _rep["folds"]:
                                _row = {
                                    "Quarters ago": _f["k"],
                                    "Actual": _f["actual"],
                                    "Ensemble": _f.get("ensemble"),
                                    "APE %": _f.get("ape"),
                                    "Naive": _f.get("naive"),
                                    "Band low": _f.get("low"),
                                    "Band high": _f.get("high"),
                                    "In band": ("\u2705" if _f.get("in_band")
                                                else ("\u274C" if "in_band" in _f else "")),
                                }
                                for _mn, _mv in (_f.get("preds") or {}).items():
                                    _row[_mn] = _mv
                                _fold_rows.append(_row)
                            st.html(_rc_html_table(pd.DataFrame(_fold_rows)))

                            _mm = pd.DataFrame({
                                "Model": list(_rep["model_mape"].keys()),
                                "MAPE %": list(_rep["model_mape"].values()),
                                "Median APE %": [_rep["model_median_ape"].get(k)
                                                 for k in _rep["model_mape"]],
                                "Bias %": [_rep["model_bias"].get(k)
                                           for k in _rep["model_mape"]],
                            })
                            st.caption("Per-model walk-forward accuracy (drives the blend weights)")
                            st.html(_rc_html_table(_mm))
                    except Exception as _bte:
                        st.error(f"Backtest failed: {_bte}")

        with st.expander("How to read this table"):
            st.markdown(
                "**Date source (Src)**\n"
                "- `NSE` = official event calendar (100% accurate).\n"
                "- `Yahoo` = fallback (~60% reliable, sometimes off by days).\n\n"
                "**Financials source (Fin Src)**\n"
                "- `Screener` = Screener.in scrape, typically 12\u201320 quarters of history \u2014 the ensemble works best here.\n"
                "- `Yahoo` = fallback, usually only 4\u20135 quarters (bare minimum, single model only).\n\n"
                "**TV** \u2014 opens the NSE symbol directly in TradingView for chart confirmation.\n\n"
                "The default table is intentionally compact for pre-result selection. Open **Show full diagnostic table** or download CSV if you need model/range/MAPE/debug columns.\n\n"
                "**Qtrs** \u2014 how many quarters of history we actually had. \u226512 = "
                "green (strong), 6\u201311 = yellow (usable), <6 = red (thin).\n\n"

                "**Result Edge / Grade** \u2014 pre-result opportunity score. It ranks names that may print strong results **before** the announcement, using recent YoY momentum, projected revenue/EPS growth, confidence, data depth, source quality, timing, and guardrail flags. `A+`/`A` rows are research-first watchlist candidates, not automatic buys.\n\n"

                "**Edge Reasons** \u2014 short explanation for the score, e.g. strong YoY revenue, projected EPS growth, deep history, high confidence, or warnings like one-off/stale data.\n\n"

                "**Prev Q End / Prev Revenue / Prev EPS** \u2014 the last quarter that has actually printed.\n\n"
                "**YoY %** \u2014 last reported quarter vs the same quarter one year ago.\n\n"
                "**Pred Revenue / EPS** \u2014 **ensemble** point projection, an "
                "inverse-MAPE **weighted** blend of up to three models (the model "
                "that has been most accurate on THIS symbol's own history gets the "
                "biggest weight):\n"
                "- `yoy` \u2014 same-quarter-last-year \u00D7 (1 + avg YoY growth over last 4 pairs), winsorized. Captures long-term trend.\n"
                "- `regression` \u2014 robust Theil\u2013Sen extrapolation on the last 8 quarters (auto-shortened to 4 on a structural break). Catches recent inflections.\n"
                "- `seasonal` \u2014 same-quarter-last-year \u00D7 (1 + last full-year growth). Preserves Q1/Q3 seasonality.\n"
                "The projection base is de-noised: a one-off spike quarter is replaced by the median of surrounding quarters.\n"
                "The **Models** column lists which fired with their weights (e.g. `seasonal 0.40 / yoy 0.40 / regression 0.20`). "
                "3-model rows are the most robust; 1-model rows are essentially just YoY.\n\n"
                "**Pred Range** \u2014 \u00B11\u03C3 band, combining spread across models and historical YoY volatility.\n\n"
                "**Flags** \u2014 guardrails; a red flag means the projection is suspicious:\n"
                "- `STALE` \u2014 last filed quarter is >150 days old (delinquent filer).\n"
                "- `ONE-OFF` \u2014 the base quarter (same-quarter-last-year) is >2\u03C3 from surrounding quarters. Projection extrapolates a spike.\n"
                "- `BREAK` \u2014 structural break in the series (mean of last 4 vs prior 4 differs >60%). Demerger / M&A / big accounting change likely.\n"
                "Flagged rows also get a 20\u201325 point confidence penalty.\n\n"
                "**Confidence** \u2014 0\u2013100:\n"
                "- Basis `mape` (green): calibrated from this tool's own past predictions vs actuals for this symbol. Most trustworthy.\n"
                "- Basis `backtest` (green): walk-forward accuracy of the models on this symbol's own history \u2014 used before enough graded predictions exist.\n"
                "- Basis `blended` (yellow): blend of realized MAPE + backtest/heuristic while the graded sample is small.\n"
                "- Basis `heuristic` (grey): no accuracy signal yet \u2014 based on past-growth consistency, ensemble breadth, and guardrails. Least trustworthy.\n\n"
                "**MAPE %** \u2014 mean absolute % error of past *graded* revenue predictions for this symbol. "
                "**Backtest MAPE %** \u2014 walk-forward error of the ensemble on this symbol's own history (available immediately, no waiting). "
                "**Graded** = number of past predictions that had actuals to compare against.\n\n"

                "**Backtest quality columns** (full table + the \U0001F9EA backtest panel):\n"
                "- `Naive MAPE %` \u2014 error of the do-nothing baseline (*next quarter = same quarter last year*).\n"
                "- `Skill vs Naive %` \u2014 `100 \u00D7 (1 \u2212 backtest MAPE / naive MAPE)`. **This is the number that matters.** "
                "A 5% MAPE sounds great but is worthless if the naive baseline also scores 5%. Rows with skill \u2264 0 are "
                "capped at 40 confidence and lose 15 Edge points.\n"
                "- `Band Hit %` \u2014 how often the actual landed inside the published \u00B11\u03C3 range. ~68% = honest interval; "
                "<40% = false precision; >95% = band too wide to be informative.\n"
                "- `Dir Hit %` \u2014 how often the YoY direction (up/down vs same quarter last year) was called correctly.\n"
                "- `Bias %` \u2014 mean **signed** error. Positive = the models systematically over-forecast this name, which is "
                "exactly the failure MAPE hides. |bias| \u2265 15% costs confidence and Edge.\n"
                "- `BT Folds` \u2014 how many past quarters could actually be scored (\u22653 needed before the metrics are trusted).\n\n"
                "**Every scan auto-logs its predictions.** Come back after the quarter "
                "prints and click **\U0001F504 Backfill actuals** \u2014 the more history "
                "you accumulate, the more of the table shifts from `heuristic` to `mape` "
                "confidence, and the numbers become meaningfully calibrated."
            )
            st.caption(
                "\u26A0\uFE0F Statistical projection only. It does NOT know about "
                "management guidance, order books, sector cycles, one-off items, or "
                "macro shocks. Cross-check with actual filings and analyst notes."
            )

    # ---- per-symbol source comparison (debug / confidence check) ----
    with st.expander("\U0001F50E Compare financial sources for one symbol", expanded=False):
        st.caption(
            "Fetch a single symbol from **MoneyControl**, **Screener** and **Yahoo** "
            "side-by-side to see how the data source changes the projection and grade "
            "(this is exactly why INDIANB can read `C neutral` on Yahoo but `A+` on "
            "MoneyControl). This does not touch the scan cache or the prediction log."
        )
        _cmp_c1, _cmp_c2 = st.columns([2, 1])
        with _cmp_c1:
            _cmp_sym = st.text_input("NSE symbol", value="", key="rc_cmp_sym",
                                     placeholder="e.g. INDIANB").strip().upper()
        with _cmp_c2:
            _cmp_go = st.button("\U0001F50E Compare sources", key="rc_cmp_go",
                                use_container_width=True)
        if _cmp_go and _cmp_sym:
            with st.spinner(f"Fetching {_cmp_sym} from MoneyControl / Screener / Yahoo..."):
                try:
                    import importlib
                    import results_calendar as _rc_cmp_mod
                    importlib.reload(_rc_cmp_mod)
                    _rows_cmp = []
                    for _src in ("MoneyControl", "Screener", "Yahoo"):
                        try:
                            _fc = _rc_cmp_mod.forecast_from_source(_cmp_sym, _src)
                        except Exception as _ce:
                            _fc = None
                        if _fc is None:
                            _rows_cmp.append({
                                "Source": _src, "Qtrs": None,
                                "Prev Revenue (₹cr)": None, "Pred Revenue (₹cr)": None,
                                "Pred Rev Growth %": None, "Pred EPS": None,
                                "Confidence": None, "Conf Basis": "\u2013",
                                "Backtest MAPE %": None, "Result Edge": None,
                                "Result Grade": "no data", "Flags": "",
                            })
                            continue
                        try:
                            _edge, _grade, _ = _rc_cmp_mod.compute_result_edge(_fc)
                        except Exception:
                            _edge, _grade = None, "?"
                        _flags = []
                        if _fc.flag_stale_data:
                            _flags.append("STALE")
                        if _fc.flag_one_off_base:
                            _flags.append("ONE-OFF")
                        if _fc.flag_structural_break:
                            _flags.append("BREAK")
                        _rows_cmp.append({
                            "Source": _src,
                            "Qtrs": _fc.n_quarters,
                            "Prev Revenue (₹cr)": _fc.prev_revenue_cr,
                            "Pred Revenue (₹cr)": _fc.predicted_revenue_cr,
                            "Pred Rev Growth %": _fc.predicted_revenue_growth_pct,
                            "Pred EPS": _fc.predicted_eps,
                            "Confidence": _fc.confidence,
                            "Conf Basis": _fc.confidence_source,
                            "Backtest MAPE %": _fc.backtest_mape_pct,
                            "Result Edge": _edge,
                            "Result Grade": _grade,
                            "Flags": " · ".join(_flags),
                        })
                    _cmp_df = pd.DataFrame(_rows_cmp)
                except Exception as _e:
                    _cmp_df = None
                    st.error(f"Compare failed: {_e}")

            if _cmp_df is not None and not _cmp_df.empty:
                def _cmp_colour_grade(v):
                    s = str(v or "")
                    if s.startswith("A+"):
                        return "background-color:#1b5e20;color:white;font-weight:700;"
                    if s.startswith("A "):
                        return "background-color:#c8e6c9;color:#1b5e20;font-weight:700;"
                    if s.startswith("B"):
                        return "background-color:#fff9c4;color:#795548;font-weight:600;"
                    if s.startswith("C"):
                        return "background-color:#ffe0b2;color:#e65100;"
                    if s in ("no data", "?") or s.startswith("\u2014"):
                        return "background-color:#eceff1;color:#455a64;"
                    return "background-color:#ffcdd2;color:#b71c1c;"

                _cmp_fmt = {
                    "Prev Revenue (\u20B9cr)": "{:,.2f}",
                    "Pred Revenue (\u20B9cr)": "{:,.2f}",
                    "Pred Rev Growth %": "{:+.1f}",
                    "Pred EPS": "{:,.2f}",
                    "Backtest MAPE %": "{:.1f}",
                }
                st.html(_rc_html_table(
                    _cmp_df,
                    fmt=_cmp_fmt,
                    colour={"Result Grade": _cmp_colour_grade},
                ))

                # Highlight the best (highest edge) source as a recommendation.
                try:
                    _valid = _cmp_df.dropna(subset=["Result Edge"])
                    if not _valid.empty:
                        _best = _valid.sort_values("Result Edge", ascending=False).iloc[0]
                        st.success(
                            f"Best source for **{_cmp_sym}**: **{_best['Source']}** "
                            f"(Edge {int(_best['Result Edge'])}, {_best['Result Grade']}, "
                            f"{int(_best['Qtrs']) if pd.notna(_best['Qtrs']) else '?'} qtrs). "
                            "Set **MoneyControl financials = always** to prefer the deeper source."
                        )
                except Exception:
                    pass
        elif _cmp_go and not _cmp_sym:
            st.warning("Enter a symbol to compare.")
