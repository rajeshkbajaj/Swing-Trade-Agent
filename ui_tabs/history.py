"""History section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import json
import pandas as pd
import re
import streamlit as st
from datetime import datetime

def render(*, OUTPUT_DIR, _score_cols, section) -> None:
    section("Saved scan snapshots")
    files = sorted((p for p in OUTPUT_DIR.glob("*.json") if re.search(r"_\d{8}_\d{6}\.json$", p.name)),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        st.info("No saved snapshots yet \u2014 run a scan and click **Save**.")
    else:
        labels = [f"{p.name}  ({datetime.fromtimestamp(p.stat().st_mtime):%Y-%m-%d %H:%M:%S})" for p in files]
        choice = st.selectbox("Snapshot", labels)
        picked = files[labels.index(choice)]
        data = json.loads(picked.read_text())
        if isinstance(data, list) and data:
            with st.container(border=True):
                df_hist = pd.DataFrame(data)
                if "score" in df_hist.columns:
                    df_hist = df_hist.drop(
                        columns=["market_cap_cr", "trailing_pe", "roe_pct", "debt_to_equity"],
                        errors="ignore",
                    )
                    df_hist = df_hist.rename(columns={
                        "symbol": "Symbol", "score": "Score", "price": "Price",
                        "stop_loss": "Stop Loss", "target": "Target", "risk_reward": "R:R",
                        "technical_score": "Tech", "fundamental_score": "Fund",
                        "fundamental_reasons": "Fund Reasons",
                    })
                    if "Tech" not in df_hist.columns and "Score" in df_hist.columns:
                        df_hist.insert(df_hist.columns.get_loc("Score") + 1, "Tech", df_hist["Score"])
                    if "Fund" not in df_hist.columns:
                        insert_at = df_hist.columns.get_loc("Tech") + 1 if "Tech" in df_hist.columns else len(df_hist.columns)
                        df_hist.insert(insert_at, "Fund", 50)
                    else:
                        df_hist["Fund"] = df_hist["Fund"].fillna(50)
                    if "Fund Reasons" in df_hist.columns:
                        df_hist["Fund Reasons"] = df_hist["Fund Reasons"].apply(
                            lambda v: " · ".join(v) if isinstance(v, list) else (v or "")
                        )
                    if "Symbol" in df_hist.columns:
                        df_hist.insert(
                            df_hist.columns.get_loc("Symbol") + 1, "Chart",
                            "https://www.tradingview.com/chart/?symbol=NSE:" + df_hist["Symbol"].astype(str),
                        )
                    cfg = {k: v for k, v in _score_cols().items() if k in df_hist.columns}
                    st.dataframe(df_hist, width="stretch", hide_index=True, column_config=cfg)
                else:
                    st.dataframe(df_hist, width="stretch", hide_index=True)
            st.download_button("\u2B07\ufe0f Download this file", picked.read_text(),
                               file_name=picked.name, mime="application/json")
        else:
            st.json(data)
