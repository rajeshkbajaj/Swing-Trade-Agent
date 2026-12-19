"""
Reverse-engineer the technical setup behind Telegram calls, then scan our
universe for similar setups.

Steps
  1. python telegram_calls.py --days 120          -> output/telegram_calls.csv
  2. python call_analysis.py study                -> output/call_features.csv,
                                                     output/call_profile.json,
                                                     output/call_study_report.md
  3. python call_analysis.py scan [--universe fno|file.txt] [--top 25]
                                                  -> output/call_like_scan.csv

Features are computed using ONLY data up to the close before the call date
(no look-ahead). Forward returns (5/10/20d) and a simple target/SL hit test
measure whether the channel's calls actually worked.
"""
from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

import indicators as ind
import json_store

OUT = Path(__file__).parent / "output"
OUT.mkdir(exist_ok=True)
CALLS_CSV = OUT / "telegram_calls.csv"
FEATURES_CSV = OUT / "call_features.csv"
PROFILE_JSON = OUT / "call_profile.json"
REPORT_MD = OUT / "call_study_report.md"
SCAN_CSV = OUT / "call_like_scan.csv"

# Persistent history for later analysis (never overwritten).
FEATURE_STORE = OUT / "call_features_all.csv"   # every call ever studied, deduped
STUDY_DIR = OUT / "study_history"               # one snapshot folder per study run
STUDY_LOG = OUT / "study_runs.csv"              # one row per study run
SCAN_LOG = OUT / "scan_history.csv"             # every scan result, with timestamp

FEATURES = [
    "rsi14", "adx14", "close_vs_ema20", "close_vs_ema50", "close_vs_ema200",
    "ema20_slope5", "dist_20d_high", "dist_52w_high", "vol_ratio20", "atr_pct",
    "ret5", "ret20", "rs_vs_nifty20", "range10_atr", "macd_hist_pos",
]


def _flatten(df: pd.DataFrame) -> pd.DataFrame:
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df


def _download(symbol: str, period: str = "3y") -> pd.DataFrame | None:
    try:
        df = yf.download(f"{symbol}.NS", period=period, interval="1d",
                         progress=False, auto_adjust=False)
    except Exception:
        return None
    if df is None or df.empty or len(df) < 220:
        return None
    return _flatten(df).dropna(subset=["Close"])


def compute_features(df: pd.DataFrame, bench_close: pd.Series | None) -> pd.DataFrame:
    """Per-bar feature frame (each row uses data up to that bar's close)."""
    c, h, l, v = df["Close"], df["High"], df["Low"], df["Volume"]
    f = pd.DataFrame(index=df.index)
    e20, e50, e200 = ind.ema(c, 20), ind.ema(c, 50), ind.ema(c, 200)
    a = ind.atr(h, l, c, 14)
    f["rsi14"] = ind.rsi(c, 14)
    f["adx14"] = ind.adx(h, l, c, 14)["ADX_14"]
    f["close_vs_ema20"] = (c / e20 - 1) * 100
    f["close_vs_ema50"] = (c / e50 - 1) * 100
    f["close_vs_ema200"] = (c / e200 - 1) * 100
    f["ema20_slope5"] = (e20 / e20.shift(5) - 1) * 100
    f["dist_20d_high"] = (c / h.rolling(20).max() - 1) * 100
    f["dist_52w_high"] = (c / h.rolling(252, min_periods=120).max() - 1) * 100
    f["vol_ratio20"] = v / v.rolling(20).mean()
    f["atr_pct"] = a / c * 100
    f["ret5"] = c.pct_change(5) * 100
    f["ret20"] = c.pct_change(20) * 100
    f["range10_atr"] = (h.rolling(10).max() - l.rolling(10).min()) / a
    f["macd_hist_pos"] = (ind.macd(c).iloc[:, 1] > 0).astype(float)
    if bench_close is not None:
        b20 = bench_close.reindex(df.index).ffill().pct_change(20) * 100
        f["rs_vs_nifty20"] = f["ret20"] - b20
    else:
        f["rs_vs_nifty20"] = np.nan
    return f


def _bench() -> pd.Series | None:
    try:
        b = _flatten(yf.download("^NSEI", period="3y", interval="1d",
                                 progress=False, auto_adjust=False))
        return b["Close"]
    except Exception:
        return None


def study() -> None:
    if not CALLS_CSV.exists():
        raise SystemExit("Run telegram_calls.py first.")
    calls = pd.read_csv(CALLS_CSV)
    calls["date"] = pd.to_datetime(calls["date"])
    bench = _bench()
    rows = []
    cache: dict[str, pd.DataFrame | None] = {}
    for _, r in calls.iterrows():
        sym = r["symbol"]
        if sym not in cache:
            cache[sym] = _download(sym)
        df = cache[sym]
        if df is None:
            continue
        feats = compute_features(df, bench)
        idx = df.index.tz_localize(None) if df.index.tz is not None else df.index
        pos = idx.searchsorted(r["date"])  # first bar on/after the call date
        # Calls are posted DURING the session, so that bar's open is already in the
        # past when the message arrives -- using it is look-ahead bias. Enter at the
        # NEXT bar's open instead.
        entry_pos = pos + 1
        if pos < 1 or entry_pos >= len(df):
            continue
        fe = feats.iloc[pos - 1]  # last completed close BEFORE the call date
        if fe.isna().sum() > 4:
            continue
        entry_px = float(df["Open"].iloc[entry_pos])
        direction = str(r.get("direction") if pd.notna(r.get("direction")) else "") or "BULL"
        sign = -1.0 if direction == "BEAR" else 1.0
        is_option = bool(str(r.get("opt") if pd.notna(r.get("opt")) else ""))
        rec = {"date": r["date"].date(), "symbol": sym, "direction": direction,
               "entry_px": entry_px, **fe.to_dict()}
        for n in (5, 10, 20):
            if entry_pos + n < len(df):
                # direction-adjusted: positive = the call's view was right
                rec[f"fwd{n}"] = sign * (float(df["Close"].iloc[entry_pos + n]) / entry_px - 1) * 100
        # Outcome on the UNDERLYING. Option premiums in the text are not stock levels,
        # so ATR-based levels are used for option calls (target 2x ATR, stop 1x ATR).
        atr_val = float(ind.atr(df["High"], df["Low"], df["Close"], 14).iloc[pos - 1])
        tgt = entry_px + sign * 2 * atr_val
        sl = entry_px - sign * 1 * atr_val
        if not is_option and sign > 0:
            if pd.notna(r.get("target")) and r["target"] > entry_px:
                tgt = r["target"]
            if pd.notna(r.get("sl")) and 0 < r["sl"] < entry_px:
                sl = r["sl"]
        outcome = "open"
        for j in range(entry_pos, min(entry_pos + 20, len(df))):
            lo, hi = float(df["Low"].iloc[j]), float(df["High"].iloc[j])
            hit_sl = lo <= sl if sign > 0 else hi >= sl
            hit_tg = hi >= tgt if sign > 0 else lo <= tgt
            if hit_sl:
                outcome = "sl"
                break
            if hit_tg:
                outcome = "target"
                break
        rec["outcome"] = outcome
        rows.append(rec)

    feat = pd.DataFrame(rows)
    if feat.empty:
        raise SystemExit("No usable calls (symbols not found on Yahoo / too little history).")
    now = datetime.now()
    feat["date"] = feat["date"].astype(str)
    feat["run_at"] = now.isoformat(timespec="seconds")
    feat.to_csv(FEATURES_CSV, index=False)  # this run only

    # Merge into the cumulative store so calls that age out of the Telegram
    # window are kept, and the profile improves as more calls are studied.
    if FEATURE_STORE.exists():
        old = pd.read_csv(FEATURE_STORE, dtype={"date": str})
        feat = pd.concat([old, feat], ignore_index=True)
    feat = feat.drop_duplicates(["date", "symbol", "direction"], keep="last")
    feat = feat.sort_values(["date", "symbol"]).reset_index(drop=True)
    feat.to_csv(FEATURE_STORE, index=False)

    # Per-direction profile (BULL = CE/breakout calls, BEAR = PE/breakdown calls).
    def _band(sub: pd.DataFrame) -> dict:
        p = {}
        for k in FEATURES:
            s = sub[k].dropna()
            if len(s) >= 5:
                p[k] = {"p10": float(s.quantile(.10)), "p25": float(s.quantile(.25)),
                        "median": float(s.median()), "p75": float(s.quantile(.75)),
                        "p90": float(s.quantile(.90))}
        return p
    profiles = {}
    lines = [f"# Telegram F&O call study ({len(feat)} calls with data)\n",
             "Option calls: CE = bullish view, PE = bearish view; judged on the UNDERLYING.\n"]
    for d in ("BULL", "BEAR"):
        sub = feat[feat.direction == d]
        if len(sub) < 8:
            lines.append(f"## {d}: only {len(sub)} calls - not enough for a profile\n")
            continue
        profiles[d] = _band(sub)
        sgn = 1 if d == "BULL" else -1
        conds = {
            "Close > EMA20": (sub.close_vs_ema20 > 0).mean(),
            "Close > EMA50": (sub.close_vs_ema50 > 0).mean(),
            "Close > EMA200": (sub.close_vs_ema200 > 0).mean(),
            "EMA20 rising (5d)": (sub.ema20_slope5 > 0).mean(),
            "RSI > 50": (sub.rsi14 > 50).mean(),
            "ADX > 20": (sub.adx14 > 20).mean(),
            "Within 3% of 20d high": (sub.dist_20d_high > -3).mean(),
            "Within 10% of 52w high": (sub.dist_52w_high > -10).mean(),
            "Volume > 1.2x avg": (sub.vol_ratio20 > 1.2).mean(),
            "Outperforming Nifty (20d)": (sub.rs_vs_nifty20 > 0).mean(),
            "MACD hist > 0": sub.macd_hist_pos.mean(),
        }
        lines.append(f"## {d} calls (n={len(sub)})\n")
        lines.append("Share meeting each condition:")
        for k, v in sorted(conds.items(), key=lambda x: -x[1]):
            lines.append(f"- {k}: {v:.0%}")
        lines.append("\nFeature ranges (p25 / median / p75):")
        for k, v in profiles[d].items():
            lines.append(f"- {k}: {v['p25']:.2f} / {v['median']:.2f} / {v['p75']:.2f}")
        lines.append("\nUnderlying move after the call (direction-adjusted, + = view right):")
        for c in ("fwd5", "fwd10", "fwd20"):
            if c in sub:
                s = sub[c].dropna()
                lines.append(f"- {c}: mean {s.mean():.2f}%  median {s.median():.2f}%  "
                             f"win-rate {(s > 0).mean():.0%}  (n={len(s)})")
        oc = sub.outcome.value_counts(normalize=True)
        lines.append(f"- 2xATR target before 1xATR stop (20d): {oc.get('target', 0):.0%}; "
                     f"stop first: {oc.get('sl', 0):.0%}; neither: {oc.get('open', 0):.0%}\n")

    json_store.write_json(PROFILE_JSON, profiles, indent=2)
    REPORT_MD.write_text("\n".join(lines), encoding="utf-8")

    # Keep a permanent snapshot of this run and log it.
    snap = STUDY_DIR / now.strftime("%Y%m%d_%H%M%S")
    snap.mkdir(parents=True, exist_ok=True)
    for src in (PROFILE_JSON, REPORT_MD, FEATURE_STORE, FEATURES_CSV):
        shutil.copy2(src, snap / src.name)
    run_row = pd.DataFrame([{
        "run_at": now.isoformat(timespec="seconds"),
        "calls_this_run": int((feat["run_at"] == now.isoformat(timespec="seconds")).sum()),
        "calls_total": len(feat),
        "bull_n": int((feat.direction == "BULL").sum()),
        "bear_n": int((feat.direction == "BEAR").sum()),
        "snapshot": str(snap.relative_to(OUT)),
    }])
    run_row.to_csv(STUDY_LOG, mode="a", header=not STUDY_LOG.exists(), index=False)

    print("\n".join(lines))
    print(f"\nSaved: {FEATURES_CSV}, {PROFILE_JSON}, {REPORT_MD}")
    print(f"History: {FEATURE_STORE} ({len(feat)} calls), snapshot {snap}")


def _hard_filters(cur: pd.Series, direction: str) -> bool:
    if direction == "BEAR":
        return bool(cur.close_vs_ema50 < 0 and cur.close_vs_ema20 < 2 and cur.rsi14 < 55)
    return bool(cur.close_vs_ema50 > 0 and cur.close_vs_ema20 > -2 and cur.rsi14 > 45)
def similarity(cur: pd.Series, prof: dict) -> float:
    """0-100: share of features inside the p25-p75 band, plus partial credit up to p10-p90."""
    total, got = 0, 0.0
    for k, v in prof.items():
        x = cur.get(k)
        if pd.isna(x):
            continue
        total += 1
        if v["p25"] <= x <= v["p75"]:
            got += 1.0
        elif v["p10"] <= x <= v["p90"]:
            got += 0.5
    return 100 * got / total if total else 0.0
def _swing_rules() -> dict:
    """Filters learned by research/strategy_builder.py (empty dict if not built yet)."""
    p = OUT / "swing_strategy.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text()).get("filters", {})
    except Exception:
        return {}


def _passes_swing(cur: pd.Series, rules: dict) -> bool:
    for col, op, thr in (tuple(v) for v in rules.values()):
        x = cur.get(col)
        if pd.isna(x):
            return False
        if (op == ">" and not x > thr) or (op == "<" and not x < thr):
            return False
    return True


def scan(universe: list[str], top: int, direction: str | None = None,
         progress=None, swing_only: bool = False) -> pd.DataFrame:
    """Rank `universe` by similarity to the channel's BULL / BEAR call profile.

    When the learned swing rules exist, each BULL row is flagged `swing_ok`;
    `swing_only=True` keeps just those (the higher-expectancy subset).
    """
    if not PROFILE_JSON.exists():
        raise SystemExit("Run `call_analysis.py study` first.")
    profiles = json.loads(PROFILE_JSON.read_text())
    rules = _swing_rules()
    dirs = [direction] if direction else [d for d in ("BULL", "BEAR") if d in profiles]
    bench = _bench()
    rows = []
    for i, sym in enumerate(universe):
        if progress:
            progress(i + 1, len(universe))
        df = _download(sym, "2y")
        if df is None:
            continue
        cur = compute_features(df, bench).iloc[-1]
        if cur.isna().sum() > 4:
            continue
        close = float(df["Close"].iloc[-1])
        atr_now = float(ind.atr(df["High"], df["Low"], df["Close"], 14).iloc[-1])
        for d in dirs:
            if d not in profiles or not _hard_filters(cur, d):
                continue
            ok = _passes_swing(cur, rules) if (d == "BULL" and rules) else False
            if swing_only and d == "BULL" and rules and not ok:
                continue
            sgn = 1 if d == "BULL" else -1
            rows.append({"symbol": sym, "direction": d,
                         "similarity": round(similarity(cur, profiles[d]), 1),
                         "swing_ok": ok,
                         "close": round(close, 2),
                         "stop": round(close - sgn * atr_now, 2),
                         "target": round(close + sgn * 2 * atr_now, 2),
                         **{k: round(float(cur[k]), 2) for k in ("rsi14", "adx14", "vol_ratio20",
                                                                  "dist_20d_high", "close_vs_ema20")}})
    res = pd.DataFrame(rows)
    if res.empty:
        return res
    res = (res.sort_values(["swing_ok", "similarity"], ascending=[False, False])
              .groupby("direction").head(top))
    res.to_csv(SCAN_CSV, index=False)

    # Append to the scan history so results can be compared over time.
    logged = res.assign(scan_at=datetime.now().isoformat(timespec="seconds"),
                        universe_size=len(universe))
    if SCAN_LOG.exists():
        logged = pd.concat([pd.read_csv(SCAN_LOG), logged], ignore_index=True)
    logged.to_csv(SCAN_LOG, index=False)
    return res


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["study", "scan"])
    ap.add_argument("--universe", default="fno", help="'fno' or path to a text file of symbols")
    ap.add_argument("--top", type=int, default=25)
    a = ap.parse_args()
    if a.cmd == "study":
        study()
        return
    if a.universe == "fno":
        from fno_list import FNO_SYMBOLS
        uni = sorted(FNO_SYMBOLS)
    else:
        uni = [s.strip().upper() for s in Path(a.universe).read_text().replace(",", "\n").split() if s.strip()]
    res = scan(uni, a.top)
    print(res.to_string(index=False) if not res.empty else "No matches.")


if __name__ == "__main__":
    main()

