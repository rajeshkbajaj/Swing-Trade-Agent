"""
Sector rotation / outlook engine.

Gauges which NSE *sectors* are turning bullish or bearish over a short (next
week, ~5 trading days) and medium (next month, ~21 trading days) horizon.

Why sector indices, not stock aggregation?
    Aggregating per-stock sectors via yfinance `.info` is slow, rate-limited and
    noisy. NSE publishes sectoral *indices* (NIFTY BANK, NIFTY IT, ...) that have
    clean, long daily history on Yahoo -- the same data path `regime.py` uses.

Can we really predict next week / next month?
    No one can predict prices. What we *can* do is measure trend + momentum, which
    is empirically persistent over 1 week - 3 months (cross-sectional momentum,
    Jegadeesh & Titman 1993). So the "outlook" is a **trend-continuation
    probability**, not a crystal ball. Each sector is classified from:

      * price vs EMA20 / EMA50 / EMA200  (trend structure)
      * ROC over the horizon-appropriate lookback (raw momentum)
      * relative strength vs NIFTY 50    (is it leading or lagging the market?)
      * RSI + EMA20 slope                (momentum state & direction)

    These blend into a 0-100 "bull score" and a Bullish / Neutral / Bearish label
    per horizon, plus an expected drift estimate for that horizon.

Decision-support only -- NOT financial advice.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

import indicators
import json_store

# ---------------------------------------------------------------- universe
# NSE sectoral / thematic indices with reliable Yahoo tickers (more come from
# NSE via NSE_HISTORY_INDICES below). Anything that
# fails to download is silently skipped, so it is safe to list extras.
SECTOR_INDICES: dict[str, str] = {
    "NIFTY BANK": "^NSEBANK",
    "NIFTY IT": "^CNXIT",
    "NIFTY AUTO": "^CNXAUTO",
    "NIFTY FMCG": "^CNXFMCG",
    "NIFTY PHARMA": "^CNXPHARMA",
    "NIFTY METAL": "^CNXMETAL",
    "NIFTY REALTY": "^CNXREALTY",
    "NIFTY ENERGY": "^CNXENERGY",
    "NIFTY INFRA": "^CNXINFRA",
    "NIFTY PSU BANK": "^CNXPSUBANK",
    "NIFTY FIN SERVICES": "NIFTY_FIN_SERVICE.NS",
    "NIFTY PSE": "^CNXPSE",
}

# Indices Yahoo only quotes for the latest day (no history). Their daily history
# comes from NSE instead: display name -> short name NSE uses in history rows.
NSE_HISTORY_INDICES: dict[str, str] = {
    "NIFTY MEDIA": "NIFTY MEDIA",
    "NIFTY COMMODITIES": "NIFTY COMMODITIES",
    "NIFTY PRIVATE BANK": "NIFTY PVT BANK",
    "NIFTY HEALTHCARE INDEX": "NIFTY HEALTHCARE",
    "NIFTY CONSUMER DURABLES": "NIFTY CONSR DURBL",
    "NIFTY OIL & GAS": "NIFTY OIL AND GAS",
    "NIFTY CEMENT": "NIFTY CEMENT",
    "NIFTY CHEMICALS": "NIFTY CHEMICALS",
    "NIFTY INDIA DEFENCE": "NIFTY IND DEFENCE",
    "NIFTY CAPITAL MARKETS": "NIFTY CAPITAL MKT",
    "NIFTY INDIA RAILWAYS PSU": "NIFTY RAILWAYSPSU",
    "NIFTY CPSE": "NIFTY CPSE",
    "NIFTY INDIA MANUFACTURING": "NIFTY INDIA MFG",
    "NIFTY INDIA DIGITAL": "NIFTY IND DIGITAL",
    "NIFTY INDIA TOURISM": "NIFTY IND TOURISM",
    "NIFTY EV & NEW AGE AUTOMOTIVE": "NIFTY EV",
}
NSE_TICKER_PREFIX = "NSE:"
ALL_SECTOR_NAMES: tuple[str, ...] = (*SECTOR_INDICES, *NSE_HISTORY_INDICES)

BENCHMARK_TICKER = "^NSEI"          # NIFTY 50
VIX_TICKER = "^INDIAVIX"             # India VIX (implied vol)
_PERIOD = "1y"                       # enough for a 200-EMA + 63d lookbacks

# Trading-day horizons (cumulative projection length).
TODAY_DAYS = 1       # next session
WEEK_DAYS = 5        # this week (~5 trading days)
NEXTWEEK_DAYS = 10   # by end of next week (~10 trading days)
MONTH_DAYS = 21      # next month (~21 trading days)

# Every complete outlook must carry these horizon keys. Snapshots on disk that
# predate a horizon addition are treated as stale and ignored (forces a fresh
# analysis) so the UI never shows a half-populated set of tabs.
EXPECTED_HORIZONS = ("today", "week", "nextweek", "month")

# Classification thresholds on the 0-100 bull score.
_BULL_CUT = 60
_BEAR_CUT = 40

# India-VIX dampening. Momentum-continuation is less reliable when implied vol
# is high, so we pull bull scores toward neutral (50). Below ELEVATED -> no
# dampening; at/above HIGH -> maximum pull (_VIX_MAX_DAMP).
_VIX_ELEVATED = 17.0
_VIX_HIGH = 22.0
_VIX_MAX_DAMP = 0.5                  # at extreme vol, halve the deviation from 50

# On-disk persistence (mirrors the output-snapshot pattern used elsewhere).
_STATE_FILE = Path(__file__).parent / "output" / "sector_outlook.json"
_HISTORY_FILE = Path(__file__).parent / "output" / "sector_history.json"

# Map yfinance/GICS sector names (as returned by sector_lookup) to the closest
# NSE sectoral index, so a per-stock scan can borrow the index outlook as a
# "sector tailwind". Approximate by design -- GICS != NSE taxonomy.
SECTOR_YF_MAP: dict[str, str] = {
    "Technology": "NIFTY IT",
    "Financial Services": "NIFTY FIN SERVICES",
    "Healthcare": "NIFTY PHARMA",
    "Consumer Defensive": "NIFTY FMCG",
    "Consumer Cyclical": "NIFTY AUTO",
    "Basic Materials": "NIFTY METAL",
    "Energy": "NIFTY ENERGY",
    "Real Estate": "NIFTY REALTY",
    "Industrials": "NIFTY INFRA",
    "Communication Services": "NIFTY MEDIA",
    "Utilities": "NIFTY ENERGY",
}


# ---------------------------------------------------------------- dataclass
@dataclass
class SectorOutlook:
    name: str
    ticker: str
    last: float
    # per-horizon: {"week": {...}, "month": {...}}
    horizons: dict[str, dict] = field(default_factory=dict)
    rs_vs_nifty_21: float | None = None   # 21d relative strength vs NIFTY (pct-points)
    rsi: float | None = None
    trend_note: str = ""
    volume_ratio: float | None = None    # today_vol / 20d_avg_vol (NEW)
    momentum_delta: dict | None = None   # {"horizon": score_delta} (NEW)

    def row(self, horizon: str) -> dict:
        h = self.horizons.get(horizon, {})
        return {
            "Sector": self.name,
            "Outlook": h.get("label", "n/a"),
            "Bull score": h.get("score"),
            "Exp. move %": h.get("exp_move_pct"),
            "Momentum % (lookback)": h.get("roc_pct"),
            "RS vs NIFTY %": self.rs_vs_nifty_21,
            "RSI": self.rsi,
            "Trend": self.trend_note,
        }


# ---------------------------------------------------------------- indicators
def _ema(s: pd.Series, span: int) -> pd.Series:
    return s.ewm(span=span, adjust=False).mean()


def _rsi(close: pd.Series, length: int = 14) -> float | None:
    if len(close) < length + 1:
        return None
    v = indicators.rsi(close, length).iloc[-1]
    return None if pd.isna(v) else float(v)


def _roc_pct(close: pd.Series, lookback: int) -> float | None:
    if len(close) <= lookback:
        return None
    prev = close.iloc[-lookback - 1]
    if prev == 0 or pd.isna(prev):
        return None
    return float((close.iloc[-1] / prev - 1.0) * 100.0)


# ---------------------------------------------------------------- download
def _download_close(ticker: str) -> pd.Series | None:
    try:
        df = yf.download(ticker, period=_PERIOD, interval="1d",
                         progress=False, auto_adjust=False)
    except Exception:
        return None
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if "Close" not in df:
        return None
    close = df["Close"].dropna()
    return close if len(close) else None


def _download_ohlcv(ticker: str) -> pd.DataFrame | None:
    """Download OHLCV for volume analysis."""
    try:
        df = yf.download(ticker, period=_PERIOD, interval="1d",
                         progress=False, auto_adjust=False)
    except Exception:
        return None
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if "Volume" not in df or "Close" not in df:
        return None
    return df[["Close", "Volume"]].dropna()


def _download_nse_histories() -> dict[str, pd.DataFrame]:
    """Close history for NSE_HISTORY_INDICES via one NSE session. Failures are skipped."""
    from datetime import date, timedelta

    from nse_workflow import NSEClient

    out: dict[str, pd.DataFrame] = {}
    end = date.today()
    start = end - timedelta(days=366)
    try:
        with NSEClient("Auto") as client:
            # NSE history lags the live session; append today's value from the live feed.
            live: dict[str, float] = {}
            live_day = None
            try:
                payload = client.get("/api/allIndices")
                live_day = pd.Timestamp(datetime.strptime(payload["timestamp"], "%d-%b-%Y %H:%M").date())
                live = {r["index"]: float(r["last"]) for r in payload.get("data", [])
                        if r.get("index") in NSE_HISTORY_INDICES and r.get("last")}
            except Exception:
                pass
            for name, eod_name in NSE_HISTORY_INDICES.items():
                try:
                    hist = client.index_history(name, start, end, eod_name)
                except Exception:
                    continue
                frame = hist.set_index("Date")[["Close"]].astype(float)
                if live_day is not None and name in live and frame.index[-1] < live_day:
                    frame.loc[live_day, "Close"] = live[name]
                frame["Volume"] = np.nan      # NSE index history has no volume
                out[name] = frame
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- scoring
def _vix_damp_factor(vix: float | None) -> float:
    """
    Return a multiplier in [1 - _VIX_MAX_DAMP, 1.0] applied to a score's
    deviation from 50. 1.0 = calm tape (no dampening), lower = high vol so the
    outlook is pulled toward neutral.
    """
    if vix is None:
        return 1.0
    if vix <= _VIX_ELEVATED:
        return 1.0
    frac = (vix - _VIX_ELEVATED) / max(_VIX_HIGH - _VIX_ELEVATED, 1e-6)
    frac = float(np.clip(frac, 0.0, 1.0))
    return 1.0 - _VIX_MAX_DAMP * frac


def _label_for(score: float) -> str:
    if score >= _BULL_CUT:
        return "\U0001F7E2 Bullish"
    if score <= _BEAR_CUT:
        return "\U0001F534 Bearish"
    return "\U0001F7E1 Neutral"


def _horizon_view(close: pd.Series, bench: pd.Series | None,
                  horizon_days: int, vix: float | None = None) -> dict:
    """
    Build the bull score + expected drift for one horizon.

    Lookback scales with the horizon: a 1-week view leans on ~2 weeks of
    momentum, a 1-month view on ~1 quarter. Score is an equal-ish blend of
    trend structure, raw momentum, relative strength and RSI positioning,
    mapped to 0-100.
    """
    lookback = max(10, horizon_days * 3)          # week->15, month->63
    ema20 = _ema(close, 20)
    ema50 = _ema(close, 50)
    ema200 = _ema(close, 200) if len(close) >= 200 else None

    last = float(close.iloc[-1])
    e20 = float(ema20.iloc[-1])
    e50 = float(ema50.iloc[-1])

    # --- trend structure (0..3) ---
    struct = 0
    struct += last > e20
    struct += e20 > e50
    if ema200 is not None:
        struct += e50 > float(ema200.iloc[-1])
        struct_max = 3
    else:
        struct_max = 2
    struct_pts = struct / struct_max * 100.0

    # --- raw momentum over the horizon lookback ---
    roc = _roc_pct(close, lookback)
    # Map ROC to 0..100 with a soft +/-12% saturation band.
    mom_pts = 50.0 if roc is None else float(np.clip(50 + roc * (50 / 12.0), 0, 100))

    # --- relative strength vs NIFTY over the horizon lookback ---
    rs = None
    if bench is not None and len(bench) > lookback:
        s_roc = _roc_pct(close, lookback)
        b_roc = _roc_pct(bench, lookback)
        if s_roc is not None and b_roc is not None:
            rs = s_roc - b_roc
    rs_pts = 50.0 if rs is None else float(np.clip(50 + rs * (50 / 8.0), 0, 100))

    # --- RSI positioning ---
    rsi = _rsi(close)
    rsi_pts = 50.0 if rsi is None else float(np.clip(rsi, 0, 100))

    # Weighted blend. Trend + momentum + RS carry most of the signal.
    score = (0.30 * struct_pts + 0.25 * mom_pts
             + 0.30 * rs_pts + 0.15 * rsi_pts)

    # India-VIX dampening: pull the deviation from neutral toward 50 when
    # implied vol is elevated (momentum continuation is less trustworthy then).
    damp = _vix_damp_factor(vix)
    score = 50.0 + (score - 50.0) * damp
    score = float(round(score, 1))

    label = _label_for(score)

    # Expected move: per-day drift over the lookback, projected to the horizon,
    # gently tempered toward 0 when the trend structure disagrees with momentum.
    exp_move = None
    if roc is not None and lookback > 0:
        per_day = roc / lookback
        raw_proj = per_day * horizon_days
        # Confidence factor from how aligned structure & momentum are (0.5..1.0).
        align = struct_pts / 100.0
        conf = 0.5 + 0.5 * (align if roc >= 0 else (1 - align))
        exp_move = float(round(raw_proj * conf * damp, 2))

    return {
        "label": label,
        "score": score,
        "exp_move_pct": exp_move,
        "roc_pct": None if roc is None else round(roc, 2),
        "lookback": lookback,
        "vix_damp": round(damp, 3),
    }


def analyze_sector(name: str, ticker: str,
                   bench: pd.Series | None,
                   vix: float | None = None,
                   prev_scores: dict | None = None,
                   ohlcv: pd.DataFrame | None = None) -> SectorOutlook | None:
    # Single download per ticker (Close + Volume) -- avoids hitting Yahoo twice
    # per sector, which was doubling network calls and tripping rate limits.
    if ohlcv is None:
        ohlcv = _download_ohlcv(ticker)
    if ohlcv is None or len(ohlcv) < 30:
        return None
    close = ohlcv["Close"]

    today = _horizon_view(close, bench, TODAY_DAYS, vix=vix)
    week = _horizon_view(close, bench, WEEK_DAYS, vix=vix)
    nextweek = _horizon_view(close, bench, NEXTWEEK_DAYS, vix=vix)
    month = _horizon_view(close, bench, MONTH_DAYS, vix=vix)
    horizons = {"today": today, "week": week, "nextweek": nextweek, "month": month}

    # Trend note from EMA stack.
    ema20 = _ema(close, 20).iloc[-1]
    ema50 = _ema(close, 50).iloc[-1]
    last = float(close.iloc[-1])
    if last > ema20 > ema50:
        note = "Up-stacked (price>EMA20>EMA50)"
    elif last < ema20 < ema50:
        note = "Down-stacked (price<EMA20<EMA50)"
    else:
        note = "Mixed / transitioning"

    rs21 = None
    if bench is not None:
        s = _roc_pct(close, 21)
        b = _roc_pct(bench, 21)
        if s is not None and b is not None:
            rs21 = round(s - b, 2)

    # Volume ratio (today_vol / 20d_avg) from the same OHLCV frame.
    vol_ratio = None
    if len(ohlcv) >= 20:
        today_vol = float(ohlcv["Volume"].iloc[-1])
        avg_vol_20 = float(ohlcv["Volume"].iloc[-20:].mean())
        if avg_vol_20 > 0:
            vol_ratio = round(today_vol / avg_vol_20, 2)

    # Momentum delta: compare each horizon's score to previous run.
    mom_delta = {}
    if prev_scores and name in prev_scores:
        prev_h = prev_scores[name].get("horizons", {})
        for h_name in EXPECTED_HORIZONS:
            prev_score = prev_h.get(h_name, {}).get("score")
            curr_score = horizons.get(h_name, {}).get("score")
            if prev_score is not None and curr_score is not None:
                mom_delta[h_name] = round(curr_score - prev_score, 1)

    return SectorOutlook(
        name=name,
        ticker=ticker,
        last=last,
        horizons=horizons,
        rs_vs_nifty_21=rs21,
        rsi=None if (r := _rsi(close)) is None else round(r, 1),
        trend_note=note,
        volume_ratio=vol_ratio,
        momentum_delta=mom_delta if mom_delta else None,
    )


def analyze_all(max_workers: int = 8) -> list[SectorOutlook]:
    """Download + analyze every sector index in parallel. NIFTY is the benchmark."""
    bench = _download_close(BENCHMARK_TICKER)

    # India VIX (latest close) drives the confidence dampening.
    vix = None
    vix_ser = _download_close(VIX_TICKER)
    if vix_ser is not None and len(vix_ser):
        try:
            vix = float(vix_ser.iloc[-1])
        except Exception:
            vix = None

    # Load previous run for momentum delta computation.
    prev_outs, _ = load_state()
    prev_scores = {o.name: asdict(o) for o in prev_outs} if prev_outs else {}

    results: list[SectorOutlook] = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(analyze_sector, name, tkr, bench, vix, prev_scores): name
                for name, tkr in SECTOR_INDICES.items()}
        # NSE-only indices share one NSE session (fetched sequentially) while Yahoo downloads run.
        for name, frame in _download_nse_histories().items():
            futs[ex.submit(analyze_sector, name, NSE_TICKER_PREFIX + name, bench, vix,
                           prev_scores, frame)] = name
        for fut in as_completed(futs):
            try:
                out = fut.result()
            except Exception:
                out = None
            if out is not None:
                results.append(out)
    return results


def to_frame(outlooks: list[SectorOutlook], horizon: str) -> pd.DataFrame:
    """Ranked DataFrame (bullish first) for a given horizon ('week' | 'month')."""
    rows = [o.row(horizon) for o in outlooks]
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    return df.sort_values("Bull score", ascending=False,
                          na_position="last").reset_index(drop=True)


# ---------------------------------------------------------------- persistence
def save_state(outlooks: list[SectorOutlook], vix: float | None = None) -> None:
    """Persist the latest outlook to disk so the tab survives app restarts."""
    try:
        _STATE_FILE.parent.mkdir(exist_ok=True)
        payload = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "vix": vix,
            "outlooks": [asdict(o) for o in outlooks],
        }
        json_store.write_json(_STATE_FILE, payload, indent=0)
    except Exception:
        pass


def load_state() -> tuple[list[SectorOutlook], str | None]:
    """
    Return (outlooks, iso_timestamp) from disk, or ([], None) if unavailable.

    A snapshot is only accepted if EVERY outlook carries all EXPECTED_HORIZONS.
    Older snapshots (saved before a horizon was added) are treated as stale and
    rejected so the tab shows a "re-analyze" prompt instead of half-empty tabs.
    """
    if not _STATE_FILE.exists():
        return [], None
    try:
        data = json.loads(_STATE_FILE.read_text())
    except Exception:
        return [], None
    outs: list[SectorOutlook] = []
    for d in data.get("outlooks", []):
        try:
            o = SectorOutlook(**d)
        except Exception:
            continue
        if not all(h in (o.horizons or {}) for h in EXPECTED_HORIZONS):
            # Stale snapshot missing a newer horizon -> discard the whole set.
            return [], None
        outs.append(o)
    return outs, data.get("ts")


# ---------------------------------------------------------------- mapping
def outlook_index(outlooks: list[SectorOutlook]) -> dict[str, SectorOutlook]:
    """{sector_name: SectorOutlook} for O(1) lookup."""
    return {o.name: o for o in outlooks}


def sector_tailwind(yf_sector: str | None,
                    outlooks: list[SectorOutlook],
                    horizon: str = "month") -> dict | None:
    """
    Map a per-stock yfinance/GICS sector to its NSE-index outlook for the given
    horizon. Returns {"index": name, "label": ..., "score": ...} or None if the
    sector can't be mapped or has no data.
    """
    if not yf_sector:
        return None
    idx_name = SECTOR_YF_MAP.get(yf_sector)
    if not idx_name:
        return None
    o = outlook_index(outlooks).get(idx_name)
    if o is None:
        return None
    h = o.horizons.get(horizon, {})
    if not h:
        return None
    return {"index": idx_name, "label": h.get("label"), "score": h.get("score")}


def tailwind_bonus(score: float | None,
                   bull_bonus: int = 4, bear_penalty: int = 4) -> int:
    """
    Convert a sector bull score into a small +/- adjustment for a stock score.
    Bullish sector (score >= _BULL_CUT) -> +bull_bonus; bearish -> -bear_penalty;
    neutral -> 0. Kept intentionally small so it nudges, never dominates.
    """
    if score is None:
        return 0
    if score >= _BULL_CUT:
        return int(bull_bonus)
    if score <= _BEAR_CUT:
        return int(-bear_penalty)
    return 0


# ---------------------------------------------------------------- consensus / breadth
def consensus(outlook: SectorOutlook) -> dict:
    """
    Multi-horizon agreement for one sector. A sector that is Bullish across
    Today/Week/Next-week/Month is a far stronger signal than one bullish only
    today. Returns {"bull", "bear", "neutral", "net", "agree", "avg_score"}.
    """
    bull = bear = neu = 0
    scores = []
    for h in EXPECTED_HORIZONS:
        hv = outlook.horizons.get(h, {})
        lbl = hv.get("label", "") or ""
        sc = hv.get("score")
        if sc is not None:
            scores.append(float(sc))
        if "Bullish" in lbl:
            bull += 1
        elif "Bearish" in lbl:
            bear += 1
        else:
            neu += 1
    net = bull - bear
    if bull == len(EXPECTED_HORIZONS):
        agree = "\U0001F7E2 Full bull"
    elif bear == len(EXPECTED_HORIZONS):
        agree = "\U0001F534 Full bear"
    elif net > 0:
        agree = "Lean bull"
    elif net < 0:
        agree = "Lean bear"
    else:
        agree = "Mixed"
    return {
        "bull": bull, "bear": bear, "neutral": neu, "net": net,
        "agree": agree,
        "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
    }


def breadth(outlooks: list[SectorOutlook], horizon: str = "month") -> dict:
    """
    Market breadth for a horizon: counts of Bullish / Neutral / Bearish sectors
    plus % bullish and a one-word market bias (pre-market risk-on/off check).
    """
    bull = bear = neu = 0
    for o in outlooks:
        lbl = o.horizons.get(horizon, {}).get("label", "") or ""
        if "Bullish" in lbl:
            bull += 1
        elif "Bearish" in lbl:
            bear += 1
        else:
            neu += 1
    total = max(bull + bear + neu, 1)
    pct_bull = round(bull / total * 100, 0)
    if pct_bull >= 60:
        bias = "\U0001F7E2 Risk-ON (broad strength)"
    elif pct_bull <= 25:
        bias = "\U0001F534 Risk-OFF (broad weakness)"
    else:
        bias = "\U0001F7E1 Mixed / selective"
    return {"bull": bull, "neutral": neu, "bear": bear,
            "pct_bull": pct_bull, "bias": bias, "total": total}


def prime_sectors(outlooks: list[SectorOutlook], top_k: int = 5) -> pd.DataFrame:
    """
    Rank the best sectors to *fish for stocks in* by a composite of multi-horizon
    agreement, month bull score, momentum acceleration and volume confirmation.
    Only sectors leaning bullish (consensus net >= 1) are eligible.
    """
    rows = []
    for o in outlooks:
        c = consensus(o)
        if c["net"] < 1:
            continue
        month_sc = o.horizons.get("month", {}).get("score") or 50.0
        mom_today = (o.momentum_delta or {}).get("today", 0.0) or 0.0
        vol = o.volume_ratio or 1.0
        prime = (c["net"] / len(EXPECTED_HORIZONS) * 40.0
                 + float(np.clip((month_sc - 50) / 50, 0, 1)) * 40.0
                 + float(np.clip(mom_today / 15.0, -1, 1)) * 12.0
                 + float(np.clip((vol - 1.0) / 1.0, 0, 1)) * 8.0)
        rows.append({
            "Sector": o.name,
            "Agreement": c["agree"],
            "Month score": month_sc,
            "Momentum": momentum_arrow(mom_today),
            "Vol": f"{vol:.1f}x",
            "Prime score": round(prime, 1),
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    return (df.sort_values("Prime score", ascending=False)
              .head(top_k).reset_index(drop=True))


# ---------------------------------------------------------------- divergence & heatmap
def get_divergence(outlook: SectorOutlook) -> str | None:
    """
    Detect if a sector's short-term and long-term outlooks disagree significantly.
    Returns a flag like "📉 Daily Bullish, Month Bearish" or None if aligned.
    """
    today = outlook.horizons.get("today", {}).get("label")
    month = outlook.horizons.get("month", {}).get("label")
    if not today or not month:
        return None
    if ("Bullish" in today and "Bearish" in month):
        return "⚠️ Today Bullish, Month Bearish (short-term pop, structural weakness)"
    elif ("Bearish" in today and "Bullish" in month):
        return "🔄 Today Bearish, Month Bullish (oversold, reversal watch)"
    return None


def momentum_arrow(delta: float | None) -> str:
    """Return an emoji arrow showing momentum direction & magnitude."""
    if delta is None or delta == 0:
        return "➡️"
    if delta > 10:
        return "📈📈"  # strong acceleration
    if delta > 3:
        return "📈"
    if delta < -10:
        return "📉📉"  # strong deceleration
    if delta < -3:
        return "📉"
    return "➡️"


def heatmap_frame(outlooks: list[SectorOutlook], horizon: str = "month") -> pd.DataFrame:
    """
    Build a heatmap-friendly DataFrame: sectors × 1 column (bull score for that horizon).
    Intended for st.dataframe(...) with background_gradient (or a custom color mapper).
    """
    rows = []
    for o in outlooks:
        h = o.horizons.get(horizon, {})
        score = h.get("score")
        label = h.get("label", "n/a")
        mom_d = o.momentum_delta.get(horizon) if o.momentum_delta else None
        rows.append({
            "Sector": o.name,
            "Score": score,
            "Label": label,
            "Momentum": momentum_arrow(mom_d),
            "Vol": f"{o.volume_ratio:.1f}x" if o.volume_ratio else "—",
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    return df.sort_values("Score", ascending=False, na_position="last").reset_index(drop=True)


def load_history() -> dict:
    """Load historical runs {iso_date: [outlooks]}."""
    if not _HISTORY_FILE.exists():
        return {}
    try:
        return json.loads(_HISTORY_FILE.read_text())
    except Exception:
        return {}


def save_history_run(outlooks: list[SectorOutlook], keep: int = 90) -> None:
    """Append this run to the history file, keeping only the most recent `keep`."""
    hist = load_history()
    ts = datetime.now().isoformat(timespec="seconds")
    hist[ts] = [asdict(o) for o in outlooks]
    # Trim to the most-recent `keep` runs so the file can't grow unbounded.
    if len(hist) > keep:
        for old in sorted(hist.keys())[:-keep]:
            hist.pop(old, None)
    try:
        _HISTORY_FILE.parent.mkdir(exist_ok=True)
        json_store.write_json(_HISTORY_FILE, hist, indent=0)
    except Exception:
        pass


def accuracy_scorecard(outlooks: list[SectorOutlook] | None = None,
                       horizon: str = "today") -> pd.DataFrame | None:
    """
    Directional hit-rate of each sector's call, validated against the actual
    move of the sector index between consecutive runs.

    For each sector and each pair of consecutive *dates* in history:
      * take the earlier run's `horizon` label (Bullish / Bearish / Neutral)
      * compute the realized return: (next.last - curr.last) / curr.last
      * a Bullish call is a HIT if the index went up; Bearish if it went down.
        Neutral calls are skipped (no directional claim).

    Returns a per-sector DataFrame [Win rate %, Calls, Avg move %] sorted by
    win-rate, or None if there isn't enough history yet. Because runs are
    de-duplicated to one-per-date, this needs >= 2 distinct days.
    """
    hist = load_history()
    if not hist or len(hist) < 2:
        return None

    # De-duplicate to the LAST run of each calendar date (avoids comparing two
    # same-day runs, which have ~0 move and would pollute the hit-rate).
    by_date: dict[str, list[dict]] = {}
    for ts in sorted(hist.keys()):
        day = ts[:10]
        by_date[day] = hist[ts]          # later timestamp overwrites -> last run wins
    dates = sorted(by_date.keys())[-10:]  # last 10 distinct days
    if len(dates) < 2:
        return None

    scores: dict[str, dict] = {}
    for sec_name in ALL_SECTOR_NAMES:
        hits = 0
        calls = 0
        moves: list[float] = []
        for i in range(len(dates) - 1):
            curr = next((d for d in by_date[dates[i]] if d.get("name") == sec_name), None)
            nxt = next((d for d in by_date[dates[i + 1]] if d.get("name") == sec_name), None)
            if not curr or not nxt:
                continue
            label = (curr.get("horizons", {}) or {}).get(horizon, {}).get("label", "")
            c_last, n_last = curr.get("last"), nxt.get("last")
            if not label or c_last in (None, 0) or n_last is None:
                continue
            ret = (float(n_last) - float(c_last)) / abs(float(c_last)) * 100.0
            if "Bullish" in label:
                calls += 1
                moves.append(ret)
                hits += 1 if ret > 0 else 0
            elif "Bearish" in label:
                calls += 1
                moves.append(-ret)   # a correct bearish call = negative move
                hits += 1 if ret < 0 else 0
            # Neutral -> no directional claim, skip.
        if calls:
            scores[sec_name] = {
                "Win rate %": round(hits / calls * 100, 1),
                "Calls": calls,
                "Avg move %": round(sum(moves) / len(moves), 2) if moves else 0.0,
            }
    if not scores:
        return None
    df = pd.DataFrame(scores).T
    return df.sort_values("Win rate %", ascending=False)


