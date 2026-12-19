"""
Deep-dive analysis for A+ result-grade stocks (Results Calendar).

For each A+ symbol it produces one row with:
  - company info (name, sector, industry, 52w range, beta) from yfinance
  - fundamental metrics + score (reuses fundamentals.fetch_fundamentals)
  - technical summary + 0-100 technical score (reuses indicators.py)
  - blended overall score and a verdict

Overall = tech/fund/holding blend, weights from config.A_PLUS_WEIGHTS (default
55% / 30% / 15%). If shareholding is unavailable, falls back to the tech/fund
blend. Company profile comes from the cached fundamentals lookup (one Yahoo call).

Network-bound; run it on demand, not on every rerun.
"""
from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pandas as pd

import config
import fundamentals
import indicators as ind
import swing_scorer

W_TECH, W_FUND, W_HOLD = 0.55, 0.30, 0.15


def _weights() -> tuple[float, float, float]:
    w = getattr(config, "A_PLUS_WEIGHTS", None) or {}
    t = float(w.get("tech", W_TECH))
    f = float(w.get("fund", W_FUND))
    h = float(w.get("hold", W_HOLD))
    total = t + f + h
    if total <= 0:
        return W_TECH, W_FUND, W_HOLD
    return t / total, f / total, h / total


def a_plus_symbols(df: pd.DataFrame | None) -> pd.DataFrame:
    """Return only the A+ rows of the results-calendar DataFrame."""
    if df is None or df.empty or "Result Grade" not in df.columns or "Symbol" not in df.columns:
        return pd.DataFrame()
    mask = df["Result Grade"].astype(str).str.startswith("A+")
    return df.loc[mask].reset_index(drop=True)


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def _fundamental(symbol: str) -> dict[str, Any]:
    """Fundamentals + company profile from ONE cached fundamentals lookup."""
    fs = fundamentals.fetch_fundamentals(symbol)
    return {
        "Company": fs.company or symbol,
        "Sector": fs.sector or "",
        "Industry": fs.industry or "",
        "52w High": fs.high_52w,
        "52w Low": fs.low_52w,
        "Beta": fs.beta,
        "Fund Score": fs.score,
        "Mkt Cap (cr)": fs.market_cap_cr,
        "P/E": fs.trailing_pe,
        "Fwd P/E": fs.forward_pe,
        "ROE %": fs.roe_pct,
        "ROCE %": fs.roce_pct,
        "D/E": fs.debt_to_equity,
        "Margin %": fs.profit_margin_pct,
        "Rev Gr %": fs.revenue_growth_pct,
        "Earn Gr %": fs.earnings_growth_pct,
        "Fund Notes": "; ".join(fs.reasons[:4]),
    }


def _daily_bars(symbol: str) -> pd.DataFrame | None:
    """Upstox daily candles when a valid token exists, else Yahoo (fail-soft)."""
    df = None
    try:
        import upstox_client
        df = upstox_client.get_daily_candles(symbol)
    except Exception:
        df = None
    if df is None:
        df = swing_scorer._download(symbol)
    return df


def _technical(symbol: str) -> dict[str, Any]:
    df = swing_scorer.drop_forming_bar(_daily_bars(symbol))
    if df is None or len(df) < 60:
        return {"Tech Score": None, "Trend": "no data"}

    close = pd.to_numeric(df["Close"], errors="coerce")
    high = pd.to_numeric(df["High"], errors="coerce")
    low = pd.to_numeric(df["Low"], errors="coerce")
    vol = pd.to_numeric(df["Volume"], errors="coerce")

    ema20 = ind.ema(close, 20)
    ema50 = ind.ema(close, 50)
    rsi = ind.rsi(close, 14)
    macd_hist = ind.macd(close)["MACDh_12_26_9"]
    adx_df = ind.adx(high, low, close, 14)
    adx_v, dmp, dmn = adx_df["ADX_14"], adx_df["DMP_14"], adx_df["DMN_14"]
    atr_v = ind.atr(high, low, close, 14)

    last = _num(close.iloc[-1])
    e20, e50 = _num(ema20.iloc[-1]), _num(ema50.iloc[-1])
    r = _num(rsi.iloc[-1])
    mh = _num(macd_hist.iloc[-1])
    adx_last, dmp_last, dmn_last = _num(adx_v.iloc[-1]), _num(dmp.iloc[-1]), _num(dmn.iloc[-1])
    atr_last = _num(atr_v.iloc[-1])
    hi = _num(high.max())
    ret_63 = (last / _num(close.iloc[-64]) - 1) * 100 if len(close) > 64 else None
    vol_avg = _num(vol.iloc[-21:-1].mean())
    vol_ratio = (_num(vol.iloc[-1]) / vol_avg) if vol_avg else None

    # Scored checks (total 100).
    checks = [
        (last is not None and e20 is not None and last > e20, 15, "Price > EMA20"),
        (e20 is not None and e50 is not None and e20 > e50, 15, "EMA20 > EMA50"),
        (last is not None and e50 is not None and last > e50, 10, "Price > EMA50"),
        (r is not None and 45 <= r <= 70, 15, f"RSI healthy ({r:.0f})" if r else "RSI"),
        (mh is not None and mh > 0, 15, "MACD bullish"),
        (adx_last is not None and dmp_last is not None and dmn_last is not None
         and adx_last > 20 and dmp_last > dmn_last, 10, "ADX trend up"),
        (hi is not None and last is not None and last >= 0.9 * hi, 10, "Within 10% of 6m high"),
        (ret_63 is not None and ret_63 > 0, 10, "3m return positive"),
    ]
    tech_score = sum(p for ok, p, _ in checks if ok)
    passed = [label for ok, _, label in checks if ok]
    failed = [label for ok, _, label in checks if not ok]

    if tech_score >= 70:
        trend = "Bullish"
    elif tech_score >= 45:
        trend = "Neutral"
    else:
        trend = "Weak"

    stop = target = None
    if last is not None and atr_last is not None:
        stop = round(last - config.STOP_LOSS_ATR_MULT * atr_last, 2)
        target = round(last + config.TARGET_ATR_MULT * atr_last, 2)

    return {
        "Price": round(last, 2) if last is not None else None,
        "Tech Score": tech_score,
        "Trend": trend,
        "RSI": round(r, 1) if r is not None else None,
        "ADX": round(adx_last, 1) if adx_last is not None else None,
        "MACD Hist": round(mh, 3) if mh is not None else None,
        "3m Ret %": round(ret_63, 1) if ret_63 is not None else None,
        "From 6m High %": round((last / hi - 1) * 100, 1) if (last and hi) else None,
        "Vol vs 20d": round(vol_ratio, 2) if vol_ratio is not None else None,
        "Stop": stop,
        "Target": target,
        "Tech Passed": ", ".join(passed),
        "Tech Failed": ", ".join(failed),
    }


_EMPTY_HOLDING = {
    "Holding Score": None, "Holding Qtr": None,
    "Promoter %": None, "Promoter Δ": None, "Promoter 4Q Δ": None,
    "FII %": None, "FII Δ": None, "FII 4Q Δ": None,
    "DII %": None, "DII Δ": None, "DII 4Q Δ": None,
    "Public %": None, "Holders Δ %": None, "Holding Notes": "",
}


def _series_find(rows: dict[str, list], prefix: str) -> list | None:
    for label, vals in rows.items():
        if label.startswith(prefix):
            return vals
    return None


def _change(vals: list | None, lag: int) -> float | None:
    """Latest value minus the value `lag` quarters earlier (None if unknown)."""
    if not vals or len(vals) <= lag:
        return None
    cur, prev = vals[-1], vals[-1 - lag]
    if cur is None or prev is None:
        return None
    return round(cur - prev, 2)


def score_holding(data: dict | None) -> dict[str, Any]:
    """Score a parsed shareholding dict ({'quarters', 'rows'}) into 0-100.

    Trend signals use the 4-quarter change when there is enough history, since
    a single quarter is noisy; the QoQ change is still reported for reference.
    Pure function (no network) so it can be unit-tested.
    """
    if not data:
        return {**_EMPTY_HOLDING, "Holding Notes": "shareholding unavailable"}

    rows = data.get("rows") or {}
    quarters = data.get("quarters") or []

    prom_s = _series_find(rows, "promoter")
    fii_s = _series_find(rows, "fii")
    dii_s = _series_find(rows, "dii")
    pub_s = _series_find(rows, "public")
    cnt_s = _series_find(rows, "no. of shareholders")

    prom = prom_s[-1] if prom_s else None
    fii = fii_s[-1] if fii_s else None
    dii = dii_s[-1] if dii_s else None
    pub = pub_s[-1] if pub_s else None

    prom_d, fii_d, dii_d = _change(prom_s, 1), _change(fii_s, 1), _change(dii_s, 1)
    prom_4, fii_4, dii_4 = _change(prom_s, 4), _change(fii_s, 4), _change(dii_s, 4)
    # Prefer the 4Q trend for scoring; fall back to QoQ when history is short.
    prom_t = prom_4 if prom_4 is not None else prom_d
    fii_t = fii_4 if fii_4 is not None else fii_d
    dii_t = dii_4 if dii_4 is not None else dii_d
    span = "4Q" if prom_4 is not None else "QoQ"

    score = 50
    notes: list[str] = []
    if prom is not None:
        if prom >= 50:
            score += 8
            notes.append(f"High promoter stake {prom:.0f}%")
        elif prom < 25:
            score -= 6
            notes.append(f"⚠ Low promoter stake {prom:.0f}%")
    if prom_t is not None:
        if prom_t >= 0.5:
            score += 10
            notes.append(f"Promoters buying (+{prom_t:.2f}pp {span})")
        elif prom_t <= -1.0:
            score -= 12
            notes.append(f"⚠ Promoters selling ({prom_t:.2f}pp {span})")
    if fii_t is not None:
        if fii_t >= 2.0:
            score += 8
            notes.append(f"FIIs accumulating (+{fii_t:.2f}pp {span})")
        elif fii_t <= -2.0:
            score -= 8
            notes.append(f"⚠ FIIs selling ({fii_t:.2f}pp {span})")
    if dii_t is not None:
        if dii_t >= 2.0:
            score += 6
            notes.append(f"DIIs accumulating (+{dii_t:.2f}pp {span})")
        elif dii_t <= -2.0:
            score -= 6
            notes.append(f"⚠ DIIs selling ({dii_t:.2f}pp {span})")
    if fii is not None and dii is not None and fii + dii >= 20:
        score += 5
        notes.append(f"Strong institutional base (FII+DII {fii + dii:.0f}%)")

    # Shareholder count: falling count usually means shares moving to big holders.
    cnt_pct = _pct_change(cnt_s, 1)
    if cnt_pct is not None:
        if cnt_pct <= -5:
            score += 4
            notes.append(f"Shareholder count down {cnt_pct:.0f}% QoQ")
        elif cnt_pct >= 5:
            score -= 4
            notes.append(f"⚠ Shareholder count up {cnt_pct:+.0f}% QoQ")

    return {
        "Holding Score": max(0, min(100, int(round(score)))),
        "Holding Qtr": quarters[-1] if quarters else None,
        "Promoter %": prom, "Promoter Δ": prom_d, "Promoter 4Q Δ": prom_4,
        "FII %": fii, "FII Δ": fii_d, "FII 4Q Δ": fii_4,
        "DII %": dii, "DII Δ": dii_d, "DII 4Q Δ": dii_4,
        "Public %": pub, "Holders Δ %": cnt_pct,
        "Holding Notes": "; ".join(notes) if notes else "No notable holding changes",
    }


def _pct_change(vals: list | None, lag: int) -> float | None:
    if not vals or len(vals) <= lag:
        return None
    cur, prev = vals[-1], vals[-1 - lag]
    if not cur or not prev:
        return None
    return round((cur / prev - 1) * 100, 1)


def _holding_metrics(symbol: str) -> dict[str, Any]:
    import screener_client

    data = screener_client.fetch_shareholding(symbol)
    if not data:
        return dict(_EMPTY_HOLDING, **{"Holding Notes": "shareholding unavailable"})
    return score_holding(data)


def _verdict(overall: int) -> str:
    if overall >= 70:
        return "Strong"
    if overall >= 55:
        return "Moderate"
    return "Avoid for now"


def _analyze_one(rec: dict[str, Any]) -> dict[str, Any]:
    symbol = str(rec.get("Symbol", "")).strip().upper().replace(".NS", "")
    row: dict[str, Any] = {
        "Symbol": symbol,
        "Result Grade": rec.get("Result Grade"),
        "Result Edge": rec.get("Result Edge"),
        "Announce": rec.get("Announce"),
    }
    row.update({"Company": symbol, "Sector": "", "Industry": ""})
    try:
        row.update(_fundamental(symbol))
    except Exception as e:
        row.update({"Fund Score": None, "Fund Notes": f"error: {e}"})
    try:
        row.update(_technical(symbol))
    except Exception as e:
        row.update({"Tech Score": None, "Trend": f"error: {e}"})
    try:
        row.update(_holding_metrics(symbol))
    except Exception as e:
        row.update({"Holding Score": None, "Holding Notes": f"error: {e}"})

    ft, tt = row.get("Fund Score"), row.get("Tech Score")
    ht = row.get("Holding Score")
    wt, wf, wh = _weights()
    if ft is not None and tt is not None and ht is not None:
        overall = round(wt * int(tt) + wf * int(ft) + wh * int(ht))
        row["Overall"] = int(overall)
        row["Verdict"] = _verdict(int(overall))
    elif ft is not None and tt is not None:
        overall = fundamentals.blend_score(int(tt), int(ft))
        row["Overall"] = overall
        row["Verdict"] = _verdict(overall)
    else:
        row["Overall"] = None
        row["Verdict"] = "Insufficient data"
    return row


_COLUMNS = [
    "Symbol", "Company", "Sector", "Industry", "Result Grade", "Result Edge", "Announce",
    "Price", "Overall", "Verdict", "Fund Score", "Tech Score", "Holding Score", "Trend",
    "Promoter %", "Promoter Δ", "Promoter 4Q Δ", "FII %", "FII Δ", "FII 4Q Δ",
    "DII %", "DII Δ", "DII 4Q Δ", "Public %", "Holders Δ %", "Holding Qtr",
    "Holding Notes",
    "Mkt Cap (cr)", "P/E", "Fwd P/E", "ROE %", "ROCE %", "D/E", "Margin %",
    "Rev Gr %", "Earn Gr %", "RSI", "ADX", "MACD Hist", "3m Ret %",
    "From 6m High %", "Vol vs 20d", "Stop", "Target", "52w High", "52w Low", "Beta",
    "Tech Passed", "Tech Failed", "Fund Notes",
]


def analyze_a_plus(df: pd.DataFrame | None, max_workers: int = 6) -> pd.DataFrame:
    """Analyse every A+ row in the results calendar. Returns a ranked DataFrame."""
    picks = a_plus_symbols(df)
    if picks.empty:
        return pd.DataFrame(columns=_COLUMNS)
    records = picks.to_dict("records")
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        rows = list(ex.map(_analyze_one, records))
    try:
        fundamentals.flush_cache()
    except Exception:
        pass
    out = pd.DataFrame(rows)
    for c in _COLUMNS:
        if c not in out.columns:
            out[c] = None
    out = out[_COLUMNS].sort_values(
        ["Overall", "Result Edge"], ascending=[False, False], na_position="last"
    ).reset_index(drop=True)
    return out

