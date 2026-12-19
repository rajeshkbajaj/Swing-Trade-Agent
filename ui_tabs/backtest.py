"""Backtest section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import backtest as bt
import config
import pandas as pd
import sector_lookup
import streamlit as st
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import as_completed
from dataclasses import asdict
from fno_list import FNO_SYMBOLS

def render(*, section, sl_mult, tg_mult) -> None:
    section("Historical validation of the scoring rules")

    with st.container(border=True):
        cA, cB, cC = st.columns(3)
        min_score = cA.number_input("MIN_SCORE", 0, 100, bt.MIN_SCORE, step=5)
        max_hold = cB.number_input("MAX_HOLD_DAYS", 1, 60, bt.MAX_HOLD_DAYS)
        lookback = cC.number_input("Lookback days", 90, 365 * 5, bt.LOOKBACK_DAYS, step=30)

        universe_choice = st.radio(
            "Universe",
            ["Default (NIFTY-ish 35)", "F&O universe", "Last scan results", "Custom (paste symbols)"],
            horizontal=True,
        )

        if universe_choice == "Default (NIFTY-ish 35)":
            universe = bt.DEFAULT_UNIVERSE
        elif universe_choice == "F&O universe":
            universe = sorted(FNO_SYMBOLS)
        elif universe_choice == "Last scan results":
            universe = [s.symbol for s in st.session_state.get("scored", [])]
            if not universe:
                st.warning("No scan results yet \u2014 run the Scan tab first.")
        else:
            text = st.text_area("Symbols (one per line, no .NS suffix)", height=120)
            universe = [s.strip().upper() for s in text.splitlines() if s.strip()]

        st.caption(f"Universe size: **{len(universe)}**")
        run_bt = st.button("\u25B6\ufe0f  Run backtest", type="primary", disabled=not universe, use_container_width=True)

    if run_bt:
        bt.MIN_SCORE = int(min_score)
        bt.MAX_HOLD_DAYS = int(max_hold)
        bt.LOOKBACK_DAYS = int(lookback)
        config.STOP_LOSS_ATR_MULT = sl_mult
        config.TARGET_ATR_MULT = tg_mult

        progress = st.progress(0.0, text=f"Backtesting 0 / {len(universe)}")
        all_trades: list[bt.Trade] = []
        with ThreadPoolExecutor(max_workers=config.MAX_WORKERS) as ex:
            futures = {ex.submit(bt.backtest_symbol, s): s for s in universe}
            done = 0
            for fut in as_completed(futures):
                done += 1
                progress.progress(done / len(universe), text=f"Backtesting {done} / {len(universe)}")
                try:
                    all_trades.extend(fut.result())
                except Exception:
                    pass
        progress.empty()
        # Persist so result widgets (e.g. walk-forward granularity) survive reruns.
        st.session_state["bt_trades"] = [asdict(t) for t in all_trades]

    # ----- Render results (from session state, so widgets are interactive) -----
    bt_rows = st.session_state.get("bt_trades")
    if bt_rows is not None:
        df_tr = pd.DataFrame(bt_rows)
        if df_tr.empty:
            st.warning("No trades triggered. Lower MIN_SCORE or widen the universe.")
        else:
            outcomes = {"TARGET": 0, "STOP": 0, "TIME": 0}
            for o in df_tr["outcome"]:
                outcomes[o] = outcomes.get(o, 0) + 1

            wins = df_tr[df_tr["r_multiple"] > 0]
            rs = df_tr["r_multiple"]
            gross_win = rs[rs > 0].sum()
            gross_loss = abs(rs[rs < 0].sum())
            # Max drawdown on the cumulative-R equity curve (ordered by exit).
            eq_ord = df_tr.sort_values("exit_date")["r_multiple"].cumsum()
            max_dd = round(float((eq_ord - eq_ord.cummax()).min()), 2) if len(eq_ord) else 0.0
            summary = {
                "trades": len(df_tr),
                "win_rate_%": round(100 * len(wins) / len(df_tr), 1),
                "avg_R": round(rs.mean(), 2),
                "total_R": round(rs.sum(), 2),
                "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else float("inf"),
                "max_dd_R": max_dd,
                "avg_days": round(df_tr["days_held"].mean(), 1),
            }

            with st.container(border=True):
                st.markdown("##### \U0001F4C8 Summary")
                cols = st.columns(len(summary))
                for (k, v), col in zip(summary.items(), cols):
                    col.metric(k, v)
                o1, o2, o3 = st.columns(3)
                o1.metric("\U0001F3AF TARGET", outcomes["TARGET"])
                o2.metric("\U0001F6D1 STOP", outcomes["STOP"])
                o3.metric("\u23F1 TIME", outcomes["TIME"])

            # Tag each trade with its sector (cached / cheap).
            if "sector" not in df_tr.columns:
                try:
                    uniq = sorted({str(s) for s in df_tr["symbol"].unique()})
                    bt_sectors = sector_lookup.get_sectors(uniq)
                    df_tr.insert(1, "sector", df_tr["symbol"].map(bt_sectors).fillna("Unknown"))
                except Exception:
                    pass

            # Sector performance breakdown.
            if "sector" in df_tr.columns and "r_multiple" in df_tr.columns:
                grp = (
                    df_tr.groupby("sector")
                    .agg(Trades=("symbol", "count"),
                         WinRate=("r_multiple", lambda s: round(100 * (s > 0).mean(), 1)),
                         AvgR=("r_multiple", lambda s: round(s.mean(), 2)))
                    .sort_values("AvgR", ascending=False)
                    .reset_index()
                    .rename(columns={"sector": "Sector"})
                )
                with st.expander("\U0001F3ED Sector performance breakdown", expanded=True):
                    st.dataframe(
                        grp, width="stretch", hide_index=True,
                        column_config={
                            "WinRate": st.column_config.NumberColumn("Win %", format="%.1f"),
                            "AvgR": st.column_config.NumberColumn("Avg R", format="%.2f"),
                        },
                    )

            # ----- Walk-forward consistency -----
            if "entry_date" in df_tr.columns and "r_multiple" in df_tr.columns:
                with st.container(border=True):
                    st.markdown("##### \U0001F4C9 Walk-forward consistency")
                    granularity = st.radio(
                        "Bucket trades by", ["Monthly", "Quarterly"],
                        horizontal=True, key="wf_gran",
                    )
                    wf = df_tr.copy()
                    wf["entry_date"] = pd.to_datetime(wf["entry_date"])
                    wf["exit_date"] = pd.to_datetime(wf["exit_date"])
                    freq = "M" if granularity == "Monthly" else "Q"
                    wf["Period"] = wf["entry_date"].dt.to_period(freq).astype(str)

                    per = (
                        wf.groupby("Period")
                        .agg(Trades=("symbol", "count"),
                             WinRate=("r_multiple", lambda s: round(100 * (s > 0).mean(), 1)),
                             AvgR=("r_multiple", lambda s: round(s.mean(), 2)),
                             TotalR=("r_multiple", lambda s: round(s.sum(), 2)))
                        .reset_index()
                    )

                    profitable = int((per["TotalR"] > 0).sum())
                    wfc1, wfc2, wfc3 = st.columns(3)
                    wfc1.metric("Periods", len(per))
                    wfc2.metric("Profitable periods", f"{profitable}/{len(per)}")
                    wfc3.metric("Consistency", f"{round(100*profitable/len(per))}%" if len(per) else "-")

                    # Equity curve (cumulative R over time, ordered by exit).
                    eq = wf.sort_values("exit_date").copy()
                    eq["Cumulative R"] = eq["r_multiple"].cumsum().round(2)
                    eq_chart = eq.set_index("exit_date")[["Cumulative R"]]
                    st.caption("Equity curve \u2014 cumulative R-multiple")
                    st.line_chart(eq_chart, height=220)

                    st.caption("Per-period performance")
                    st.dataframe(
                        per, width="stretch", hide_index=True,
                        column_config={
                            "WinRate": st.column_config.NumberColumn("Win %", format="%.1f"),
                            "AvgR": st.column_config.NumberColumn("Avg R", format="%.2f"),
                            "TotalR": st.column_config.NumberColumn("Total R", format="%.2f"),
                        },
                    )
                    st.download_button(
                        "\u2B07\ufe0f Walk-forward CSV", per.to_csv(index=False),
                        file_name="walkforward_periods.csv", mime="text/csv",
                    )

            st.markdown("##### \U0001F4DD Trade log")
            st.dataframe(df_tr, width="stretch", hide_index=True)
            st.download_button("\u2B07\ufe0f Download trades CSV", df_tr.to_csv(index=False),
                               file_name="backtest_trades.csv", mime="text/csv")

    # -------------------------------------------------------------------
    # Robustness tools: walk-forward + parameter sensitivity sweep.
    # -------------------------------------------------------------------
    st.divider()
    section("\U0001F52C Robustness \u00b7 walk-forward & sensitivity")
    st.caption(
        "A single backtest number is a point estimate. Walk-forward splits the "
        "history into contiguous folds and reruns the SAME rule on each -- a "
        "robust setup stays profitable across most folds. The sensitivity sweep "
        "varies MIN_SCORE and the SL/target ATR multiples to check that "
        "results sit on a plateau, not a spike (which would indicate overfit)."
    )

    try:
        import walk_forward as wf_mod
        from backtest import BTParams
        _WF_OK = True
    except Exception as _e:
        _WF_OK = False
        st.error(f"walk_forward module failed to import: {_e}")

    if _WF_OK:
        sub_wf, sub_sens = st.tabs(["\U0001F4CA Walk-forward", "\U0001F9EE Sensitivity sweep"])

        # ---------------- Walk-forward ----------------
        with sub_wf:
            wf_c1, wf_c2, wf_c3 = st.columns(3)
            wf_folds = wf_c1.number_input("Folds", 2, 12, 4, key="wf_folds")
            wf_apply_regime = wf_c2.toggle("Apply regime filter", value=False, key="wf_regime",
                                           help="Point-in-time NIFTY 200-EMA + VIX regime gate.")
            wf_min_score = wf_c3.number_input("MIN_SCORE", 0, 100, int(min_score),
                                              step=5, key="wf_min_score")

            wf_run = st.button("\u25B6\ufe0f Run walk-forward", key="wf_run",
                               disabled=not universe, use_container_width=True)
            if wf_run:
                params = BTParams(min_score=int(wf_min_score),
                                  max_hold_days=int(max_hold),
                                  sl_atr_mult=float(sl_mult),
                                  tgt_atr_mult=float(tg_mult),
                                  apply_regime=bool(wf_apply_regime))
                with st.spinner(f"Running walk-forward on {len(universe)} symbols x {int(wf_folds)} folds\u2026"):
                    try:
                        folds_result = wf_mod.walk_forward(
                            universe, params, folds=int(wf_folds),
                            workers=config.MAX_WORKERS,
                        )
                        st.session_state["wf_folds_df"] = wf_mod.walk_forward_frame(folds_result)
                        st.session_state["wf_stability"] = wf_mod.stability_report(folds_result)
                    except Exception as _e:
                        st.error(f"Walk-forward failed: {_e}")

            wf_df = st.session_state.get("wf_folds_df")
            wf_stab = st.session_state.get("wf_stability")
            if wf_df is not None and not wf_df.empty:
                st.markdown("##### Per-fold results")
                st.dataframe(
                    wf_df, width="stretch", hide_index=True,
                    column_config={
                        "win_rate_%": st.column_config.NumberColumn("Win %", format="%.1f"),
                        "avg_R": st.column_config.NumberColumn("Avg R", format="%.2f"),
                        "total_R": st.column_config.NumberColumn("Total R", format="%.2f"),
                        "profit_factor": st.column_config.NumberColumn("PF", format="%.2f"),
                        "max_dd_R": st.column_config.NumberColumn("Max DD (R)", format="%.2f"),
                    },
                )
                # Small equity-per-fold chart to visualise regime shifts.
                try:
                    chart_df = wf_df.set_index("fold")[["avg_R"]]
                    st.bar_chart(chart_df, height=200)
                except Exception:
                    pass

                if wf_stab and wf_stab.get("folds", 0) >= 2:
                    st.markdown("##### Stability report")
                    m = st.columns(4)
                    m[0].metric("Expectancy \u03BC (R)", wf_stab["expectancy_mean_R"])
                    m[1].metric("Expectancy \u03C3 (R)", wf_stab["expectancy_std_R"])
                    m[2].metric("Positive folds", f"{int(wf_stab['positive_fold_share']*100)}%")
                    m[3].metric("Total trades", wf_stab["total_trades"])
                    # Verdict heuristic: >=75% positive folds AND std/|mu| reasonable.
                    mu = wf_stab["expectancy_mean_R"]
                    sd = wf_stab["expectancy_std_R"]
                    positive_share = wf_stab["positive_fold_share"]
                    if mu > 0 and positive_share >= 0.75 and (sd == 0 or abs(mu) / sd >= 0.5):
                        st.success("\u2705 Robust: expectancy is positive and consistent across folds.")
                    elif mu > 0 and positive_share >= 0.5:
                        st.warning("\u26A0\ufe0f Marginal: profitable overall but inconsistent across folds.")
                    else:
                        st.error("\u274C Fragile: mostly-losing or high-variance across folds. Not tradable as-is.")

                st.download_button(
                    "\u2B07\ufe0f Walk-forward CSV", wf_df.to_csv(index=False),
                    file_name="walkforward_folds.csv", mime="text/csv",
                    key="wf_csv",
                )

        # ---------------- Sensitivity ----------------
        with sub_sens:
            s_c1, s_c2, s_c3 = st.columns(3)
            ms_text = s_c1.text_input(
                "MIN_SCORE grid (comma-sep)", value="60,65,70,75,80", key="sens_ms",
                help="Score thresholds to test.",
            )
            sl_text = s_c2.text_input(
                "SL ATR mult grid", value="1.0,1.5,2.0", key="sens_sl",
                help="Stop-loss = entry - X*ATR.",
            )
            tg_text = s_c3.text_input(
                "Target ATR mult grid", value="2.0,3.0,4.0", key="sens_tg",
                help="Fixed target = entry + X*ATR (only used if trailing exit disabled).",
            )
            sens_apply_regime = st.toggle("Apply regime filter", value=False, key="sens_regime")

            def _parse_floats(s: str) -> list[float]:
                out = []
                for tok in s.split(","):
                    tok = tok.strip()
                    if tok:
                        try:
                            out.append(float(tok))
                        except ValueError:
                            pass
                return out

            def _parse_ints(s: str) -> list[int]:
                return [int(x) for x in _parse_floats(s)]

            ms_grid = _parse_ints(ms_text)
            sl_grid = _parse_floats(sl_text)
            tg_grid = _parse_floats(tg_text)
            grid_size = max(1, len(ms_grid)) * max(1, len(sl_grid)) * max(1, len(tg_grid))
            st.caption(f"Grid: **{grid_size} cells** \u00d7 {len(universe)} symbols. "
                       f"Each cell runs a full backtest -- start small.")

            sens_run = st.button(
                f"\u25B6\ufe0f Run sweep ({grid_size} cells)", key="sens_run",
                disabled=(not universe or grid_size == 0 or grid_size > 60),
                use_container_width=True,
            )
            if grid_size > 60:
                st.warning("Grid too large (>60 cells). Trim one axis.")

            if sens_run:
                base = BTParams(min_score=int(min_score),
                                max_hold_days=int(max_hold),
                                apply_regime=bool(sens_apply_regime))
                with st.spinner(f"Sweeping {grid_size} parameter combinations\u2026"):
                    try:
                        sens_df = wf_mod.sensitivity_sweep(
                            universe, base,
                            min_score_grid=ms_grid or None,
                            sl_mult_grid=sl_grid or None,
                            tgt_mult_grid=tg_grid or None,
                            workers=config.MAX_WORKERS,
                        )
                        st.session_state["sens_df"] = sens_df
                    except Exception as _e:
                        st.error(f"Sweep failed: {_e}")

            sens_df = st.session_state.get("sens_df")
            if sens_df is not None and not sens_df.empty:
                st.markdown("##### Sweep results (sorted by avg_R)")
                sorted_df = sens_df.sort_values("avg_R", ascending=False).reset_index(drop=True)
                st.dataframe(
                    sorted_df, width="stretch", hide_index=True,
                    column_config={
                        "avg_R": st.column_config.NumberColumn("Avg R", format="%.3f"),
                        "total_R": st.column_config.NumberColumn("Total R", format="%.2f"),
                        "profit_factor": st.column_config.NumberColumn("PF", format="%.2f"),
                        "win_rate_%": st.column_config.NumberColumn("Win %", format="%.1f"),
                        "max_dd_R": st.column_config.NumberColumn("Max DD (R)", format="%.2f"),
                    },
                )
                # Heatmap: avg_R over (MIN_SCORE x SL_mult), averaged over other axes.
                try:
                    pivot = sens_df.pivot_table(
                        index="sl_mult", columns="min_score",
                        values="avg_R", aggfunc="mean",
                    )
                    st.markdown("##### Avg R heatmap  (SL mult \u00d7 MIN_SCORE)")
                    st.caption("Look for a **plateau** of positive cells, not an isolated peak.")
                    # Use pandas Styler background gradient for a cheap heatmap.
                    styled = pivot.style.background_gradient(cmap="RdYlGn", axis=None).format("{:.2f}")
                    st.dataframe(styled, use_container_width=True)
                except Exception:
                    pass
                st.download_button(
                    "\u2B07\ufe0f Sensitivity CSV", sens_df.to_csv(index=False),
                    file_name="sensitivity_sweep.csv", mime="text/csv",
                    key="sens_csv",
                )
