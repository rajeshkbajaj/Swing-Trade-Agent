"""Paper Broker section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import config
import pandas as pd
import streamlit as st

def render(*, _annotate_ml_probs, section, top_n) -> None:
    section("\U0001F4CA  Paper Broker  \u00b7  live paper trading")

    try:
        import paper_broker as pb
        _PB_OK = True
    except Exception as _e:
        _PB_OK = False
        st.error(f"paper_broker import failed: {_e}")

    if _PB_OK:
        # ---- Portfolio state + top metrics ----
        portfolio = pb.load_portfolio(default_capital=float(getattr(config, "ACCOUNT_SIZE", 100000.0)))
        s = pb.summary(portfolio)

        top = st.columns(6)
        top[0].metric("Starting", f"₹{s['starting_capital']:,.0f}")
        top[1].metric("Equity",   f"₹{s['equity_now']:,.0f}",
                       delta=f"{s['return_%']:+.2f}%")
        top[2].metric("Cash",     f"₹{s['cash']:,.0f}")
        top[3].metric("Open",     s["positions"])
        top[4].metric("Trades closed", s["trades_closed"])
        top[5].metric("Win %",    f"{s['win_rate_%']:.1f}%")

        # ---- Upstox broker connection (optional) ----
        try:
            import upstox_client as ux
            _UX_OK = True
        except Exception as _e:
            _UX_OK = False

        if _UX_OK:
            _ux_connected = ux.has_valid_token()
            _badge = ("\U0001F7E2 connected" if _ux_connected
                      else ("\U0001F7E1 configured, not logged in"
                            if ux.is_configured() else "\u26AA not configured"))
            with st.expander(f"\U0001F517 Upstox broker  \u00b7  {_badge}", expanded=not _ux_connected):
                if not ux.is_configured():
                    st.info(
                        "Add your Upstox API key & secret to connect. Easiest: set "
                        "environment variables before launching Streamlit:\n\n"
                        "```powershell\n"
                        "$env:UPSTOX_API_KEY=\"your_key\"\n"
                        "$env:UPSTOX_API_SECRET=\"your_secret\"\n"
                        "$env:UPSTOX_REDIRECT_URI=\"http://localhost:8501\"\n"
                        "```\n"
                        "Then restart the app. See **UPSTOX_SETUP.md** for the full guide."
                    )
                else:
                    if not _ux_connected:
                        st.markdown("**Step 1 — log in (once per day):**")
                        auth_url = ux.authorization_url()
                        if auth_url:
                            st.link_button("\U0001F510 Open Upstox login", auth_url,
                                           use_container_width=True)
                        st.caption(
                            "After approving, your browser is redirected to a URL like "
                            "`http://localhost:8501/?code=XXXXX`. Copy the **code** value "
                            "and paste it below."
                        )
                        ux_code = st.text_input("Paste the `code` from the redirect URL",
                                                 key="ux_code")
                        if st.button("\U0001F513 Exchange code for token", key="ux_exchange",
                                     disabled=not ux_code):
                            tok = ux.exchange_code_for_token(ux_code)
                            if tok:
                                st.success("\u2705 Connected to Upstox for today.")
                                st.rerun()
                            else:
                                st.error(f"Token exchange failed: {ux.last_auth_error()}. "
                                         "Check the API key / secret / redirect URI in Upstox, "
                                         "then log in again (codes are single-use).")
                    else:
                        cA, cB, cC = st.columns(3)
                        with cA:
                            if st.button("\U0001F4B0 Refresh funds", key="ux_funds"):
                                st.session_state["ux_funds"] = ux.get_funds()
                        with cB:
                            if st.button("\U0001F4C8 Live quote check", key="ux_ltp_test"):
                                syms = [p.symbol for p in portfolio.positions][:10] or ["RELIANCE", "TCS"]
                                st.session_state["ux_ltp_test"] = ux.get_ltp(syms)
                        with cC:
                            if st.button("\U0001F513 Log out", key="ux_logout"):
                                ux.clear_token()
                                st.rerun()

                        _funds = st.session_state.get("ux_funds")
                        if _funds:
                            try:
                                eq = _funds.get("equity", {}) or {}
                                st.caption(
                                    f"Available margin: ₹{float(eq.get('available_margin', 0)):,.0f}  "
                                    f"· Used: ₹{float(eq.get('used_margin', 0)):,.0f}"
                                )
                            except Exception:
                                st.json(_funds)
                        _ltp = st.session_state.get("ux_ltp_test")
                        if _ltp:
                            st.caption("Live LTP sample: " + "  ·  ".join(
                                f"{k} ₹{v:,.2f}" for k, v in list(_ltp.items())[:8]))

                # Session toggles used elsewhere in the tab.
                st.session_state["_ux_live_quotes"] = st.toggle(
                    "Use Upstox live quotes for mark-to-market",
                    value=st.session_state.get("_ux_live_quotes", False),
                    disabled=not _ux_connected, key="ux_live_toggle",
                    help="When on, MTM uses real Upstox LTP instead of Yahoo closes.",
                )

        # ---- Actions bar ----
        st.write("")
        ab1, ab2, ab3, ab4 = st.columns([1, 1, 1, 1])

        # (a) Ingest today's picks.
        with ab1:
            src_choice = st.selectbox(
                "Ingest source",
                ["Rules + ML  (Step 3b)", "LLM re-rank  (Step 4)", "Rules only (Step 3)"],
                key="paper_ingest_source",
                help="Which shortlist to open positions from.",
            )
        with ab2:
            paper_source_tag = ("rules_ml" if "Rules + ML" in src_choice
                                else "llm_ranked" if "LLM" in src_choice
                                else "rules_only")
            ingest_btn = st.button("\u2795 Ingest today's picks",
                                    type="primary", use_container_width=True,
                                    key="paper_ingest_btn")
        # (b) Mark-to-market (checks exits + updates equity).
        with ab3:
            mtm_btn = st.button("\U0001F504 Mark-to-market", use_container_width=True,
                                 key="paper_mtm_btn",
                                 help="Fetch latest prices, run stop/target/trail checks.")
        # (c) Danger buttons
        with ab4:
            reset_btn = st.button("\U0001F5D1\ufe0f Reset portfolio",
                                   use_container_width=True, key="paper_reset_btn",
                                   help="Wipe all state and start over.")

        # ---- Handlers ----
        if reset_btn:
            portfolio = pb.reset_portfolio(float(getattr(config, "ACCOUNT_SIZE", 100000.0)))
            st.success("Portfolio reset.")
            st.rerun()

        if ingest_btn:
            picks: list[dict] = []
            if "LLM" in src_choice:
                # Prefer live LLM state.
                ranked = st.session_state.get("llm_ranked_merged") or []
                # LLM row shape uses different keys.
                picks = [
                    {"symbol": r.get("symbol"),
                     "price": r.get("price"),
                     "stop_loss": r.get("stop_loss"),
                     "target": r.get("target"),
                     "score": r.get("rule_score", r.get("final_score", 0)),
                     "ml_prob": r.get("ml_prob"),
                     "llm_score": r.get("llm_score"),
                     "verdict": r.get("verdict")}
                    for r in ranked
                    if str(r.get("verdict", "TRADE")).upper() in ("TRADE", "WATCH")
                ]
            elif "Rules + ML" in src_choice:
                # Reproduce Step 3b's Rules+ML list.
                try:
                    import meta_labeler as _pb_ml
                    _bundle = _pb_ml.load_model()
                except Exception:
                    _bundle = None
                merged = st.session_state.get("scored", []) or []
                if _bundle is None:
                    st.warning("No ML model trained. Train one on the **ML Filter** tab first.")
                else:
                    _thr = float(_bundle.get("threshold", 0.55))
                    if merged and any(getattr(x, "ml_prob", None) is None for x in merged):
                        with st.spinner("Scoring picks with the ML model\u2026"):
                            _annotate_ml_probs(merged, _bundle)
                            st.session_state["scored"] = merged
                    approved = [x for x in merged
                                 if getattr(x, "ml_prob", None) is not None
                                 and x.ml_prob >= _thr]
                    approved = sorted(approved, key=lambda x: x.score,
                                      reverse=True)[:int(top_n)]
                    picks = [x.to_dict() for x in approved]
            else:
                merged = st.session_state.get("scored", []) or []
                picks = [x.to_dict() for x in merged[:int(top_n)]]

            if not picks:
                st.warning("No picks available. Run the Scan tab first, or "
                           "clear the ML filter if it vetoed everything.")
            else:
                portfolio, opened, skipped = pb.open_positions_from_picks(
                    picks, p=portfolio, source=paper_source_tag,
                )
                if opened:
                    st.success(f"\u2705 Opened {len(opened)}: {', '.join(opened)}")
                if skipped:
                    st.caption(f"[dim]Skipped {len(skipped)}: {', '.join(skipped) or '\u2014'}[/]")
                st.rerun()

        if mtm_btn:
            with st.spinner("Fetching quotes + checking exits\u2026"):
                # Optionally use Upstox live LTP for the equity mark.
                _live_px = None
                if st.session_state.get("_ux_live_quotes") and portfolio.positions:
                    try:
                        import upstox_client as _ux_mtm
                        _live_px = _ux_mtm.get_ltp([p.symbol for p in portfolio.positions])
                    except Exception:
                        _live_px = None
                portfolio, closed = pb.mark_and_manage(portfolio, live_prices=_live_px)
            if closed:
                for c in closed:
                    icon = "\U0001F3AF" if c.outcome == "TARGET" else (
                        "\U0001F6D1" if c.outcome == "STOP" else "\u23F1")
                    st.info(f"{icon} **{c.symbol}** closed  \u00b7  "
                            f"{c.outcome}  \u00b7  R = {c.r_multiple:+.2f}  "
                            f"\u00b7  P&L ₹{c.pnl_rupees:+.0f}")
            else:
                st.info("No exits triggered. Positions updated with the latest MTM.")
            st.rerun()

        # ---- Open positions ----
        st.markdown("##### \U0001F4CB Open positions")
        if portfolio.positions:
            open_rows = []
            # Live prices for the badge column.
            live_bars = pb._latest_bars([p.symbol for p in portfolio.positions],
                                         days=3)
            for pos in portfolio.positions:
                last = pb._last_close(live_bars.get(pos.symbol))
                cur = last if last is not None else pos.entry_price
                unreal = (cur - pos.entry_price) * pos.qty
                dist_sl = (cur - pos.running_stop) / max(0.001, cur) * 100
                dist_tg = (pos.target - cur) / max(0.001, cur) * 100
                open_rows.append({
                    "Symbol": f"https://www.tradingview.com/chart/?symbol=NSE:{pos.symbol}",
                    "Src": pos.source,
                    "Qty": pos.qty,
                    "Entry": pos.entry_price,
                    "LTP": round(cur, 2),
                    "Stop": pos.running_stop,
                    "Target": pos.target,
                    "% to SL": round(dist_sl, 1),
                    "% to TGT": round(dist_tg, 1),
                    "Unreal ₹": round(unreal, 0),
                    "Days": pos.days_open,
                    "Partial?": "\u2705" if pos.partial_hit else "",
                    "Score": pos.score,
                    "P(win)": (f"{pos.ml_prob:.2f}" if pos.ml_prob is not None else ""),
                })
            open_df = pd.DataFrame(open_rows)
            st.dataframe(
                open_df, width="stretch", hide_index=True,
                column_config={
                    "Symbol": st.column_config.LinkColumn(
                        "Symbol", help="Open on TradingView",
                        display_text=r"symbol=NSE:(.*)$",
                    ),
                    "Entry": st.column_config.NumberColumn("Entry", format="₹%.2f"),
                    "LTP":   st.column_config.NumberColumn("LTP",   format="₹%.2f"),
                    "Stop":  st.column_config.NumberColumn("Stop",  format="₹%.2f"),
                    "Target":st.column_config.NumberColumn("Target",format="₹%.2f"),
                    "Unreal ₹": st.column_config.NumberColumn("Unreal ₹", format="₹%.0f"),
                },
            )
        else:
            st.caption("No open positions. Click **Ingest today's picks** to open some.")

        # ---- Equity curve ----
        st.markdown("##### \U0001F4C8 Equity curve")
        if portfolio.equity_curve:
            eq_df = (pd.DataFrame(
                {"date": list(portfolio.equity_curve.keys()),
                 "equity": list(portfolio.equity_curve.values())})
                     .assign(date=lambda d: pd.to_datetime(d["date"]))
                     .sort_values("date").set_index("date"))
            st.line_chart(eq_df, height=240)
            # Extra risk metrics.
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Realised R", s["realised_R"])
            m2.metric("Realised ₹", f"₹{s['realised_pnl']:,.0f}")
            m3.metric("Avg R / trade", s["avg_R"])
            m4.metric("Max DD", f"₹{s['max_dd_rupees']:,.0f}")
        else:
            st.caption("Equity curve builds up as you mark-to-market each day.")

        # ---- Closed trades ----
        st.markdown("##### \U0001F4DD Closed trades")
        if portfolio.closed:
            closed_df = pd.DataFrame([c.to_dict() for c in portfolio.closed])
            # Highlight outcome column with emojis.
            emoji = {"TARGET": "\U0001F3AF TARGET", "STOP": "\U0001F6D1 STOP",
                     "TRAIL": "\U0001F4A8 TRAIL", "TIME": "\u23F1 TIME",
                     "MANUAL": "\u270B MANUAL"}
            closed_df["outcome"] = closed_df["outcome"].map(lambda x: emoji.get(x, x))
            # Prepend a Symbol link column derived from the plain symbol.
            closed_df.insert(0, "Symbol",
                             "https://www.tradingview.com/chart/?symbol=NSE:"
                             + closed_df["symbol"].astype(str))
            closed_df = closed_df.drop(columns=["symbol"])
            st.dataframe(
                closed_df.sort_values("exit_date", ascending=False),
                width="stretch", hide_index=True,
                column_config={
                    "Symbol": st.column_config.LinkColumn(
                        "Symbol", help="TradingView",
                        display_text=r"symbol=NSE:(.*)$",
                    ),
                    "pnl_rupees": st.column_config.NumberColumn("P&L ₹", format="₹%.0f"),
                    "r_multiple": st.column_config.NumberColumn("R", format="%.2f"),
                    "entry_price": st.column_config.NumberColumn("Entry", format="₹%.2f"),
                    "exit_price":  st.column_config.NumberColumn("Exit",  format="₹%.2f"),
                    "stop_loss":   st.column_config.NumberColumn("SL",    format="₹%.2f"),
                    "target":      st.column_config.NumberColumn("Target",format="₹%.2f"),
                },
            )
            st.download_button(
                "\u2B07\ufe0f Trades CSV",
                pd.DataFrame([c.to_dict() for c in portfolio.closed]).to_csv(index=False),
                file_name="paper_trades.csv", mime="text/csv",
                key="paper_trades_csv",
            )
        else:
            st.caption("Closed trades will show up here after exits fire.")

        # ---- Send orders to Upstox (guarded) ----
        if _UX_OK and ux.has_valid_token():
            st.markdown("##### \U0001F9FE Send orders to Upstox")
            st.caption(
                "Builds a BUY (delivery) + a stop-loss (SL-M) order for each of "
                "your currently OPEN paper positions. Dry-run by default — nothing "
                "is transmitted until you tick the live box (also requires "
                "`UPSTOX_ALLOW_LIVE_ORDERS = True` in config.py)."
            )
            if not portfolio.positions:
                st.caption("No open paper positions to send.")
            else:
                proposed = []
                for pos in portfolio.positions:
                    proposed.append({
                        "Symbol": pos.symbol, "Side": "BUY", "Type": "MARKET",
                        "Qty": pos.qty, "SL (SL-M)": pos.running_stop,
                    })
                st.dataframe(pd.DataFrame(proposed), width="stretch", hide_index=True)

                _allow_live = bool(getattr(config, "UPSTOX_ALLOW_LIVE_ORDERS", False))
                go_live = st.checkbox(
                    "\u26A0\ufe0f Transmit as LIVE orders (real money)",
                    value=False, key="ux_go_live", disabled=not _allow_live,
                    help=("Enable UPSTOX_ALLOW_LIVE_ORDERS in config.py to unlock."
                          if not _allow_live else "This will place REAL orders."),
                )
                if st.button("\U0001F680 Send orders", key="ux_send_orders",
                             type="primary"):
                    dry = not (go_live and _allow_live)
                    results = []
                    for pos in portfolio.positions:
                        r_buy = ux.place_order(pos.symbol, pos.qty, side="BUY",
                                               order_type="MARKET", product="D",
                                               dry_run=dry)
                        r_sl = ux.place_order(pos.symbol, pos.qty, side="SELL",
                                              order_type="SL-M", product="D",
                                              trigger_price=pos.running_stop,
                                              dry_run=dry)
                        results.append({
                            "Symbol": pos.symbol,
                            "BUY ok": r_buy.get("ok"),
                            "SL ok": r_sl.get("ok"),
                            "Mode": "DRY-RUN" if dry else "LIVE",
                        })
                    st.dataframe(pd.DataFrame(results), width="stretch", hide_index=True)
                    if dry:
                        st.info("Dry-run complete — no orders were transmitted.")
                    else:
                        st.success("Live orders submitted. Verify in your Upstox app.")
