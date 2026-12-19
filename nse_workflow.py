"""Official NSE swing-screen data and deterministic, non-advisory filters."""
from __future__ import annotations

import io
import logging
import math
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from indicators import atr, ema
from nse_calendar import _parse_nse_date

LOG = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
# NSE informational surveillance indicators that are not trading restrictions. Any other flag
# (ASM/GSM/ESM, trade-for-trade, unknown wording) still excludes the stock.
INFO_FLAG_PATTERN = re.compile(r"Scrip PE is greater than|Close to Close price mov", re.IGNORECASE)
BASE = "https://www.nseindia.in"
SOURCES = {
    "indices": f"{BASE}/market-data/live-market-indices",
    "equities": f"{BASE}/market-data/live-equity-market",
    "volume": f"{BASE}/market-data/volume-gainers-spurts",
    "preopen": f"{BASE}/market-data/pre-open-market-cm-and-emerge-market",
    "history": f"{BASE}/report-detail/eq_security",
    "reports": f"{BASE}/all-reports",
    "meetings": f"{BASE}/companies-listing/corporate-filings-board-meetings",
    "actions": f"{BASE}/companies-listing/corporate-filings-actions",
}


class NSEError(RuntimeError):
    """Data could not be retrieved or its schema could not be verified."""


_MAJOR_ACTION = re.compile(r"bonus|split|sub-division|consolidat|rights|buy\s*-?back|merger|demerger|"
                           r"amalgamation|scheme|capital reduction|spin", re.IGNORECASE)


def is_dividend_only(purpose) -> bool:
    """A cash dividend is a small, known price adjustment, not a reason to skip a swing trade."""
    text = str(purpose or "")
    return bool(re.search(r"dividend", text, re.IGNORECASE)) and not _MAJOR_ACTION.search(text)


def execution_risk_plan(account: float, cash: float, risk_pct: float,
                        entry: float, stop: float, target: float) -> dict:
    """Whole-share, unleveraged long sizing; does not execute an order."""
    values = (account, cash, risk_pct, entry, stop, target)
    if not all(math.isfinite(value) for value in values):
        raise NSEError("All trade-plan amounts must be finite numbers.")
    equity, available, percent, buy, sl, sell = map(lambda value: Decimal(str(value)), values)
    if equity <= 0 or available < 0:
        raise NSEError("Account equity must be positive and available cash cannot be negative.")
    if not Decimal("1") <= percent <= Decimal("2"):
        raise NSEError("Per-trade account risk must be between 1% and 2%.")
    if not Decimal("0") < sl < buy < sell:
        raise NSEError("A long trade requires 0 < stop-loss < entry < target.")
    risk = buy - sl
    reward = sell - buy
    budget = equity * percent / 100
    quantity = min(int(budget // risk), int(available // buy))
    return {
        "Quantity": quantity,
        "Risk budget": float(budget),
        "Planned risk": float(quantity * risk),
        "Account risk %": float(quantity * risk / equity * 100),
        "Capital required": float(quantity * buy),
        "Reward / risk": float(reward / risk),
        "Minimum 1:2 target": float(buy + 2 * risk),
        "Meets minimum R:R": reward >= 2 * risk,
    }


def number(value) -> float:
    try:
        result = float(str(value).replace(",", "").replace("%", "").strip())
        return result if math.isfinite(result) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def records(payload) -> list[dict]:
    if isinstance(payload, dict):
        payload = payload.get("data")
        if isinstance(payload, dict):
            payload = payload.get("data")
    if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
        raise NSEError("NSE returned an unrecognised table schema.")
    return payload


def require_same_session(timestamps: dict[str, str | None]) -> date:
    parsed = {name: _parse_nse_date(stamp) for name, stamp in timestamps.items()}
    if not parsed or any(day is None for day in parsed.values()) or len(set(parsed.values())) != 1:
        raise NSEError(f"NSE feeds have missing or different session dates; refresh before combining: {timestamps}")
    return date.fromisoformat(next(iter(parsed.values())))


def symbol_input(value: str) -> str:
    symbol = value.strip().upper().removesuffix(".NS")
    if not re.fullmatch(r"[A-Z0-9&_.-]{1,30}", symbol):
        raise NSEError("Enter a valid NSE equity symbol, for example INFY or M&M.")
    return symbol


class NSEClient:
    """One bounded session per user operation; no shared browser/profile.

    Browser calls run on one worker thread because Streamlit may already have
    an asyncio loop. A failed direct transport switches to browser for the batch.
    """

    def __init__(self, mode: str = "Auto"):
        if mode not in ("Auto", "API only", "Playwright"):
            raise ValueError(f"Unknown NSE transport: {mode}")
        self.mode = mode
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": BASE + "/",
        })
        self.audit: list[dict] = []
        self._browser_mode = mode == "Playwright"
        self._worker = None
        self._pw = self._browser = self._context = self._page = None
        self._index_codes = None
        self.index_dates = {}
        self.breadth = None
        self._event_payloads = {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        try:
            if self._worker:
                self._worker.submit(self._close_browser).result()
        finally:
            if self._worker:
                self._worker.shutdown()
            self.session.close()

    def _close_browser(self):
        try:
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()

    def _browser_json(self, path: str, page_url: str):
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        try:
            if self._page is None:
                self._pw = sync_playwright().start()
                self._browser = self._pw.chromium.launch(headless=True)
                self._context = self._browser.new_context()
                self._page = self._context.new_page()
                self._page.set_default_timeout(20000)
                self._page.goto(
                    page_url.replace(BASE, "https://www.nseindia.com"),
                    wait_until="domcontentloaded", timeout=30000,
                )
            result = self._page.evaluate(
                """async path => {
                    const r = await fetch(path, {signal: AbortSignal.timeout(20000)});
                    if (!r.ok) return {error: `HTTP ${r.status}`};
                    const text = await r.text();
                    try { return {payload: JSON.parse(text)}; }
                    catch { return {error: "NSE returned HTML instead of JSON"}; }
                }""", path,
            )
        except PlaywrightError as exc:
            raise NSEError(
                "Playwright could not load NSE. Install Chromium with "
                "`.\\.venv\\Scripts\\python.exe -m playwright install chromium`. "
                f"NSE may also be unavailable or blocking access: {exc}"
            ) from exc
        if "error" in result:
            raise NSEError(f"Browser NSE request failed: {result['error']}")
        return result["payload"]

    def get(self, path: str, params: dict | None = None, source: str = "indices"):
        query = path + ("?" + urlencode(params) if params else "")
        direct_error = None
        if not self._browser_mode:
            try:
                response = self.session.get(BASE + query, timeout=(5, 15))
                response.raise_for_status()
                payload = response.json()
            except (requests.RequestException, ValueError) as exc:
                direct_error = str(exc)
                if self.mode == "API only":
                    raise NSEError(f"NSE API request failed: {exc}") from exc
                LOG.warning("NSE API unavailable; switching to Playwright: %s", exc)
                self._browser_mode = True
        if self._browser_mode:
            if self._worker is None:
                self._worker = ThreadPoolExecutor(max_workers=1)
            try:
                payload = self._worker.submit(
                    self._browser_json, query, SOURCES[source],
                ).result()
            except NSEError as exc:
                raise NSEError(
                    f"{exc}" + (f" Direct API also failed: {direct_error}" if direct_error else "")
                ) from exc
        self.audit.append({
            "url": BASE + query,
            "transport": "Playwright" if self._browser_mode else "API",
            "retrieved_ist": datetime.now(IST).isoformat(timespec="seconds"),
        })
        return payload

    def indices(self):
        payload = self.get("/api/allIndices")
        rows = records(payload)
        self.index_dates = payload.get("dates", {}) if isinstance(payload, dict) else {}
        self.breadth = market_breadth(rows)
        # History rows use NSE's short index name; live "last" fills today's missing bar.
        self.index_symbols = {r["index"]: r["indexSymbol"] for r in rows if r.get("index") and r.get("indexSymbol")}
        self.index_last = {r["index"]: number(r.get("last")) for r in rows if r.get("index")}
        return rank_sectors(rows), payload.get("timestamp") if isinstance(payload, dict) else None

    def index_history(self, index: str, start: date, end: date, eod_name: str | None = None) -> pd.DataFrame:
        """Daily index OHLC. NSE returns at most ~70 sessions per request, so fetch 90-day chunks.
        `eod_name` is the short name NSE uses in history rows when it differs (e.g. NIFTY IND DEFENCE)."""
        rows, chunk = [], start
        while chunk <= end:
            chunk_end = min(chunk + timedelta(days=89), end)
            payload = self.get(
                "/api/historicalOR/indicesHistory",
                {"indexType": index, "from": chunk.strftime("%d-%m-%Y"), "to": chunk_end.strftime("%d-%m-%Y")},
                "indices",
            )
            if isinstance(payload, dict) and payload.get("error"):
                raise NSEError(f"NSE {index} history request failed: {payload.get('showMessage') or 'unknown error'}")
            rows.extend(records(payload))
            chunk = chunk_end + timedelta(days=1)
        return normalize_index_history(rows, index, eod_name)

    def equities(self, index: str):
        if self._index_codes is None:
            listing = self.get(
                "/api/NextApi/apiClient/marketWatchApi",
                {"functionName": "getIndexList"}, "equities",
            )
            groups = listing.get("data") if isinstance(listing, dict) else None
            if not isinstance(groups, dict) or not all(isinstance(group, dict) for group in groups.values()):
                raise NSEError("NSE's index-name/constituent-code mapping is unavailable.")
            self._index_codes = {name: code for group in groups.values() for name, code in group.items()
                                 if isinstance(code, str)}
        if index not in self._index_codes:
            raise NSEError(f"NSE does not list a constituent feed for {index}. Refresh sector data.")
        payload = self.get(
            "/api/NextApi/apiClient/marketWatchApi",
            {"functionName": "getIndicesData", "symbol": self._index_codes[index]}, "equities",
        )
        rows = records(payload)
        if not rows or not any("series" in row and "lastPrice" in row for row in rows):
            raise NSEError(f"No verifiable equity constituents returned for {index}.")
        inner = payload.get("data", {}) if isinstance(payload, dict) else {}
        return rows, inner.get("timestamp") if isinstance(inner, dict) else None

    def volume(self):
        payload = self.get("/api/live-analysis-volume-gainers", source="volume")
        rows = records(payload)
        if rows and not any("week1volChange" in row and "week2volChange" in row for row in rows):
            raise NSEError("NSE volume-gainers ratios are missing from the response.")
        return rows, payload.get("timestamp") if isinstance(payload, dict) else None

    def history(self, symbol: str, start: date, end: date):
        """Daily EQ OHLC + delivery. NSE silently returns only the latest ~70 sessions of a longer
        range, so fetch 90-day chunks to get the full period."""
        frames, chunk = [], start
        while chunk <= end:
            chunk_end = min(chunk + timedelta(days=89), end)
            payload = self.get(
                "/api/historicalOR/generateSecurityWiseHistoricalData",
                {"from": chunk.strftime("%d-%m-%Y"), "to": chunk_end.strftime("%d-%m-%Y"),
                 "symbol": symbol_input(symbol), "type": "priceVolumeDeliverable", "series": "EQ"},
                "history",
            )
            rows = records(payload)
            if rows:
                frames.append(normalize_history(pd.DataFrame(rows)))
            chunk = chunk_end + timedelta(days=1)
        if not frames:
            raise NSEError("NSE returned no EQ price/delivery history for this symbol and period.")
        return (pd.concat(frames, ignore_index=True).drop_duplicates("Date", keep="last")
                .sort_values("Date").reset_index(drop=True))

    def preopen(self):
        payload = self.get("/api/market-data-pre-open", {"key": "ALL"}, "preopen")
        rows = records(payload)
        if rows and not any("metadata" in row for row in rows):
            raise NSEError("NSE pre-open matching fields are missing from the response.")
        return rows, payload.get("timestamp") if isinstance(payload, dict) else None

    def split_factors(self, symbol: str, start: date, end: date) -> list[tuple[date, float]]:
        """Split/bonus ex-dates and price divisors for one symbol, oldest first."""
        symbol = symbol_input(symbol)
        rows = records(self.get(
            "/api/corporates-corporateActions",
            {"index": "equities", "symbol": symbol,
             "from_date": start.strftime("%d-%m-%Y"), "to_date": end.strftime("%d-%m-%Y")},
            "actions",
        ))
        factors: dict[date, float] = {}
        seen = set()
        for row in rows:
            if row.get("symbol") not in (None, symbol):
                continue
            factor = split_factor(row.get("subject"))
            if not factor:
                continue
            iso = _parse_nse_date(row.get("exDate"))
            if not iso:
                raise NSEError(f"Unparseable split/bonus ex-date for {symbol}.")
            key = (iso, str(row.get("subject")).strip().lower())
            if key in seen:
                continue
            seen.add(key)
            day = date.fromisoformat(iso)
            factors[day] = factors.get(day, 1.0) * factor
        return sorted(factors.items())

    def risk(self, symbol: str, entry: date, days: int):
        symbol = symbol_input(symbol)
        result = {"Surveillance": "UNVERIFIED", "Events": "UNVERIFIED", "Info flags": None, "errors": []}
        try:
            rows = records(self.get(
                "/api/NextApi/apiClient/GetQuoteApi",
                {"functionName": "getRegDetails", "symbol": symbol}, "equities",
            ))
            matching = [r for r in rows if r.get("symbol") == symbol]
            if not matching or not {"regAction", "regNote", "status"}.issubset(matching[0]):
                raise NSEError("No verifiable surveillance indicator returned for this symbol.")
            row = matching[0]
            flags = [str(row[k]) for k in ("regAction", "regNote")
                     if row.get(k) is not None and str(row[k]).strip() not in ("", "-", "NA")]
            if row["status"] != "A":
                flags.append(f"Security status: {row['status']}")
            info = [flag for flag in flags if INFO_FLAG_PATTERN.search(flag)]
            flags = [flag for flag in flags if flag not in info]
            result["Info flags"] = "; ".join(info) or None
            result["Surveillance"] = ("REVIEW / AVOID: " + "; ".join(flags)) if flags else "No indicator reported"
        except NSEError as exc:
            result["errors"].append(f"Surveillance: {exc}")
        params = {"index": "equities", "from_date": entry.strftime("%d-%m-%Y"),
                  "to_date": (entry + timedelta(days=days)).strftime("%d-%m-%Y")}
        events = []
        minor = []
        failures = []
        for kind, path, source in (
            ("Board meeting", "/api/corporate-board-meetings", "meetings"),
            ("Corporate action", "/api/corporates-corporateActions", "actions"),
        ):
            try:
                cache_key = (path, tuple(params.items()))
                if cache_key not in self._event_payloads:
                    try:
                        self._event_payloads[cache_key] = records(self.get(path, params, source))
                    except NSEError as exc:
                        self._event_payloads[cache_key] = exc
                cached = self._event_payloads[cache_key]
                if isinstance(cached, NSEError):
                    raise cached
                rows = cached
                for row in rows:
                    sym = row.get("bm_symbol") or row.get("symbol")
                    if not sym:
                        raise NSEError(f"Unrecognised {kind} record: missing symbol.")
                    if sym != symbol:
                        continue
                    raw = row.get("bm_date") if kind == "Board meeting" else row.get("exDate")
                    iso = _parse_nse_date(raw)
                    if not iso:
                        raise NSEError(f"Unparseable {kind} date for {symbol}.")
                    if entry <= date.fromisoformat(iso) <= entry + timedelta(days=days):
                        purpose = row.get("bm_purpose") or row.get("subject", "")
                        dividend_only = kind == "Corporate action" and is_dividend_only(purpose)
                        events.append({"Symbol": symbol, "Date": iso,
                                       "Type": "Dividend (not excluded)" if dividend_only else kind,
                                       "Purpose": purpose})
                        if dividend_only:
                            minor.append(f"{purpose} (ex-date {iso})")
            except NSEError as exc:
                failures.append(f"{kind}: {exc}")
        result["event_rows"] = events
        result["Minor events"] = "; ".join(minor) or None
        result["errors"].extend(failures)
        if len(events) > len(minor):
            result["Events"] = "EVENT RISK" + (" / coverage incomplete" if failures else "")
        elif not failures:
            result["Events"] = "No scheduled events reported"
        return result


BENCHMARK = "NIFTY 50"
BREADTH_INDEX = "NIFTY 500"
# 420 calendar days gives ~280 sessions, enough to warm up the 200-day EMA.
BENCHMARK_DAYS = 420
INDEX_HISTORY_COLUMNS = {
    "EOD_TIMESTAMP": "Date", "EOD_OPEN_INDEX_VAL": "Open", "EOD_HIGH_INDEX_VAL": "High",
    "EOD_LOW_INDEX_VAL": "Low", "EOD_CLOSE_INDEX_VAL": "Close",
}


def market_breadth(rows: list[dict], index: str = BREADTH_INDEX) -> dict | None:
    """Today's advancing/declining constituents of the broad index, if NSE reports them."""
    row = next((r for r in rows if r.get("index") == index), None)
    if row is None:
        return None
    advances, declines, unchanged = (number(row.get(key)) for key in ("advances", "declines", "unchanged"))
    if not all(math.isfinite(x) and x >= 0 for x in (advances, declines)) or advances + declines == 0:
        return None
    total = advances + declines + (unchanged if math.isfinite(unchanged) else 0)
    return {"Index": index, "Advances": int(advances), "Declines": int(declines), "Total": int(total),
            "Advancing %": advances / total * 100}


def normalize_index_history(rows: list[dict], index: str, eod_name: str | None = None) -> pd.DataFrame:
    if not rows or not all(set(INDEX_HISTORY_COLUMNS) <= set(row) for row in rows):
        raise NSEError(f"NSE {index} history is empty or missing OHLC fields.")
    if any(row.get("EOD_INDEX_NAME") not in (None, index, eod_name) for row in rows):
        raise NSEError(f"NSE history contains an index other than {index}.")
    df = pd.DataFrame(rows)[list(INDEX_HISTORY_COLUMNS)].rename(columns=INDEX_HISTORY_COLUMNS)
    for col in ("Open", "High", "Low", "Close"):
        df[col] = df[col].map(number)
    df["Date"] = df["Date"].map(_parse_nse_date)
    if df["Date"].isna().any() or not (df["Close"] > 0).all():
        raise NSEError(f"NSE {index} history has unrecognised dates or nonpositive closes.")
    df["Date"] = pd.to_datetime(df["Date"])
    return df.drop_duplicates("Date", keep="last").sort_values("Date").reset_index(drop=True)


def market_trend(history: pd.DataFrame) -> pd.DataFrame:
    """Point-in-time market filter: close above the 50- and 200-day EMAs with the 50-day EMA rising."""
    if len(history) < 200:
        raise NSEError(f"At least 200 {BENCHMARK} sessions are needed for its 200-day EMA.")
    frame = history[["Date", "Close"]].sort_values("Date").reset_index(drop=True)
    frame["EMA50"] = ema(frame["Close"], 50)
    frame["EMA200"] = ema(frame["Close"], 200)
    frame["Market uptrend"] = (
        (frame["Close"] > frame["EMA50"]) & (frame["Close"] > frame["EMA200"])
        & (frame["EMA50"] > frame["EMA50"].shift(5))
    )
    return frame


SCAN_SCOPES = ("Leading sectors", "Chosen sectors", "NIFTY 500")
SECTOR_COUNTS = (3, 1, 2, 4, 5)
# Offered in the "Chosen sectors" picker; names must match the official NSE index feed.
SECTOR_CHOICES = (
    "NIFTY AUTO", "NIFTY BANK", "NIFTY CEMENT", "NIFTY CHEMICALS", "NIFTY CONSUMER DURABLES",
    "NIFTY FINANCIAL SERVICES",
    "NIFTY FMCG", "NIFTY HEALTHCARE INDEX", "NIFTY IT", "NIFTY MEDIA", "NIFTY METAL",
    "NIFTY MIDCAP 100", "NIFTY OIL & GAS", "NIFTY PHARMA", "NIFTY PRIVATE BANK",
    "NIFTY PSU BANK", "NIFTY REALTY",
)
# Popular thematic indices NSE lists under "THEMATIC INDICES"; ranked and offered like sectors.
THEMATIC_CHOICES = (
    "NIFTY INDIA DEFENCE", "NIFTY CAPITAL MARKETS", "NIFTY INDIA RAILWAYS PSU", "NIFTY CPSE", "NIFTY PSE",
    "NIFTY ENERGY", "NIFTY INFRASTRUCTURE", "NIFTY INDIA MANUFACTURING", "NIFTY INDIA DIGITAL",
    "NIFTY INDIA TOURISM", "NIFTY EV & NEW AGE AUTOMOTIVE",
)
SECTOR_CHOICES = tuple(sorted(SECTOR_CHOICES + THEMATIC_CHOICES))
MAX_CHOSEN_SECTORS = 6
SECTOR_DAY_WEIGHT = 0.25


def rank_sectors(rows: list[dict]) -> pd.DataFrame:
    sectors = []
    for row in rows:
        name = row.get("index", "")
        if row.get("key") != "SECTORAL INDICES" and name not in (
            "NIFTY BANK", "NIFTY FINANCIAL SERVICES", "NIFTY MIDCAP 100", *THEMATIC_CHOICES,
        ):
            continue
        sectors.append({"Index": name, "Day %": number(row.get("percentChange")),
                        "30D %": number(row.get("perChange30d"))})
    df = pd.DataFrame(sectors, columns=["Index", "Day %", "30D %"])
    if df.empty:
        raise NSEError("No sector indices found in the official index feed.")
    # Percentile ranks keep either horizon from dominating; the 30-day trend carries 3x the weight of
    # one day's move so a single strong session can't make a sector "leading".
    df["Strength"] = 100 * (SECTOR_DAY_WEIGHT * df["Day %"].rank(pct=True)
                            + (1 - SECTOR_DAY_WEIGHT) * df["30D %"].rank(pct=True))
    return df.sort_values(["Strength", "30D %", "Index"], ascending=[False, False, True]).reset_index(drop=True)


SECTOR_TREND_DAYS = 150   # calendar days of index history for the sector EMA20/EMA50 check


def sector_uptrend(client, index: str, today: date) -> bool | None:
    """True when the index closes above its EMA20 and EMA50 (today's live value included).
    None when there is too little history to judge."""
    hist = client.index_history(index, today - timedelta(days=SECTOR_TREND_DAYS), today,
                                getattr(client, "index_symbols", {}).get(index))
    closes = hist.set_index("Date")["Close"].astype(float)
    live = getattr(client, "index_last", {}).get(index)
    if live and live > 0 and closes.index[-1].date() < today:
        closes.loc[pd.Timestamp(today)] = live
    if len(closes) < 50:
        return None
    last = closes.iloc[-1]
    return bool(last > ema(closes, 20).iloc[-1] and last > ema(closes, 50).iloc[-1])


def sector_trend_series(client, index: str, start: date, end: date) -> pd.Series | None:
    """Per-session sector uptrend (close above EMA20 and EMA50) for the historical replay.
    Sessions before the EMAs warm up are unknown (NaN). None when history is too short."""
    hist = client.index_history(index, start, end, getattr(client, "index_symbols", {}).get(index))
    closes = hist.set_index("Date")["Close"].astype(float).sort_index()
    if len(closes) < 50:
        return None
    up = ((closes > ema(closes, 20)) & (closes > ema(closes, 50))).astype(object)
    up.iloc[:49] = float("nan")
    return up


def attach_sector_trend(frame: pd.DataFrame, trend: pd.Series) -> pd.DataFrame:
    """Add a point-in-time 'Sector uptrend' column; sessions without sector data count as not passing."""
    aligned = trend[~trend.index.duplicated(keep="last")].reindex(frame["Date"], method="ffill")
    return frame.assign(**{"Sector uptrend": aligned.eq(True).to_numpy()})


_SPLIT_RE = re.compile(r"From\s+R[se]\.?\s*([\d.]+).*?To\s+R[se]\.?\s*([\d.]+)", re.IGNORECASE | re.DOTALL)
_BONUS_RE = re.compile(r"\bBonus\s+(\d+)\s*:\s*(\d+)", re.IGNORECASE)


def split_factor(subject) -> float | None:
    """Price divisor for a split/consolidation or bonus corporate action, else None.
    'Face Value Split ... From Rs 10/- ... To Re 1/-' -> 10; 'Bonus 4:1' (4 new per 1 held) -> 5."""
    text = str(subject or "")
    factor = 1.0
    if re.search(r"split|sub-division|consolidat", text, re.IGNORECASE):
        match = _SPLIT_RE.search(text)
        if match and float(match.group(1)) > 0 and float(match.group(2)) > 0:
            factor *= float(match.group(1)) / float(match.group(2))
    match = _BONUS_RE.search(text)
    if match and int(match.group(2)) > 0:
        factor *= (int(match.group(1)) + int(match.group(2))) / int(match.group(2))
    return factor if factor != 1 else None


def adjust_for_splits(history: pd.DataFrame, actions: list[tuple[date, float]]) -> pd.DataFrame:
    """Back-adjust prices (divide) and volumes (multiply) before each ex-date so EMAs, highs,
    ATR and stops are continuous. Traded value and delivery % are unchanged."""
    df = history.copy()
    prices = [c for c in ("Open", "High", "Low", "Close") if c in df]
    for ex_date, factor in actions:
        before = df["Date"].dt.date < ex_date
        df.loc[before, prices] = df.loc[before, prices] / factor
        df.loc[before, "Volume"] = df.loc[before, "Volume"] * factor
    return df


def unadjusted_gap(history: pd.DataFrame) -> str | None:
    """Describe the first overnight drop that looks like an unadjusted split/bonus, if any."""
    opens = history["Open"] if "Open" in history else history["Close"]
    ratio = opens / history["Close"].shift()
    bad = ratio[ratio <= SPLIT_GAP_RATIO]
    if bad.empty:
        return None
    i = bad.index[0]
    return f"{history.loc[i, 'Date'].date().isoformat()} opened at {bad.iloc[0]:.0%} of the prior close"


def screen_candidates(
    constituents: dict[str, list[dict]], volume: list[dict],
    max_distance: float = 5, min_volume: float = 2, *, positive_only: bool = True,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    gainers = {r.get("symbol"): r for r in volume}
    out = {}
    for index, rows in constituents.items():
        for row in rows:
            sym = row.get("symbol")
            if not sym or row.get("priority") == 1 or row.get("series") != "EQ":
                continue
            price, high = number(row.get("lastPrice")), number(row.get("yearHigh"))
            distance = (high - price) / high * 100 if high > 0 else float("nan")
            gain = gainers.get(sym, {})
            if sym in out:
                out[sym]["Indices"] += ", " + index
                continue
            out[sym] = {
                "Symbol": sym, "Indices": index, "Price": price,
                "Day %": number(row.get("pChange")), "52W High": high,
                "Below high %": distance,
                "Volume": number(row.get("totalTradedVolume")),
                "1W volume x": number(gain.get("week1volChange")),
                "2W volume x": number(gain.get("week2volChange")),
                "Quote time": row.get("lastUpdateTime"),
            }
    columns = ["Symbol", "Indices", "Price", "Day %", "52W High", "Below high %",
               "Volume", "1W volume x", "2W volume x", "Quote time"]
    df = pd.DataFrame(out.values(), columns=columns)
    if df.empty:
        return df, df.copy()
    near = df[(df["Price"] > 0) & df["Below high %"].between(0, max_distance)].copy()
    if positive_only:
        near = near[near["Day %"] > 0].copy()
    candidates = near[(near["1W volume x"] >= min_volume)
                      & (near["2W volume x"] >= min_volume)].copy()
    return (near.sort_values("Below high %").reset_index(drop=True),
            candidates.sort_values(["2W volume x", "1W volume x"], ascending=False).reset_index(drop=True))


HISTORY_COLUMNS = {
    "mTIMESTAMP": "Date", "CH_TIMESTAMP": "Date", "DATE1": "Date", "TradDt": "Date",
    "CH_SYMBOL": "Symbol", "SYMBOL": "Symbol", "TckrSymb": "Symbol",
    "CH_SERIES": "Series", "SERIES": "Series", "SctySrs": "Series",
    "CH_CLOSING_PRICE": "Close", "CLOSE_PRICE": "Close", "ClsPric": "Close",
    "CH_TRADE_HIGH_PRICE": "High", "HIGH_PRICE": "High", "HghPric": "High",
    "CH_OPENING_PRICE": "Open", "OPEN_PRICE": "Open", "OpnPric": "Open",
    "CH_TRADE_LOW_PRICE": "Low", "LOW_PRICE": "Low", "LwPric": "Low",
    "CH_TOT_TRADED_QTY": "Volume", "TTL_TRD_QNTY": "Volume", "TtlTradgVol": "Volume",
    "COP_DELIV_PERC": "Delivery %", "DELIV_PER": "Delivery %",
    "COP_DELIV_QTY": "Delivery qty", "DELIV_QTY": "Delivery qty",
}


def normalize_history(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df.columns = df.columns.str.strip()
    # mTIMESTAMP is the exchange trade date; CH_TIMESTAMP is midnight UTC-shifted.
    if "mTIMESTAMP" in df and "CH_TIMESTAMP" in df:
        df = df.drop(columns="CH_TIMESTAMP")
    df = df.rename(columns=HISTORY_COLUMNS)
    needed = {"Date", "Close", "High", "Volume"}
    if not needed.issubset(df.columns):
        raise NSEError(f"Report is missing required price/volume columns: {sorted(needed - set(df.columns))}")
    if "Delivery %" not in df:
        if "Delivery qty" not in df:
            raise NSEError("This report has no delivery data. Use Full Bhavcopy and Security Deliverable data.")
        df["Delivery %"] = df["Delivery qty"].map(number) / df["Volume"].map(number).where(
            df["Volume"].map(number) > 0) * 100
    for col in ("Close", "High", "Volume", "Delivery %"):
        df[col] = df[col].map(number)
    for col in ("Open", "Low"):
        if col in df:
            df[col] = df[col].map(number)
    if "Series" in df:
        df = df[df["Series"].astype(str).str.strip() == "EQ"].copy()
    if "Symbol" in df:
        df["Symbol"] = df["Symbol"].astype(str).str.strip().str.upper()
    df["Date"] = df["Date"].map(_parse_nse_date)
    if df["Date"].isna().any():
        raise NSEError("Report contains unrecognised trading dates.")
    df["Date"] = pd.to_datetime(df["Date"])
    df.loc[~df["Delivery %"].between(0, 100), "Delivery %"] = float("nan")
    return df.sort_values("Date").reset_index(drop=True)


DEFAULT_MIN_VOLUME = 1.5
DEFAULT_DELIVERY_UPLIFT = 1.0
BREAKOUT_WINDOW = 5
ACCUMULATION_WINDOW = 20


def delivery_signals(df: pd.DataFrame, threshold: float = 50, uplift: float = DEFAULT_DELIVERY_UPLIFT,
                     min_volume: float = DEFAULT_MIN_VOLUME) -> pd.DataFrame:
    df = df.sort_values("Date").drop_duplicates("Date", keep="last").copy()
    df["Prior 20D delivery %"] = df["Delivery %"].shift().rolling(20, min_periods=20).mean()
    df["1W volume x"] = df["Volume"] / df["Volume"].shift().rolling(5).mean().where(lambda s: s > 0)
    df["2W volume x"] = df["Volume"] / df["Volume"].shift().rolling(10).mean().where(lambda s: s > 0)
    df["20D price breakout"] = df["Close"] > df["High"].shift().rolling(20, min_periods=20).max()
    df["Delivery spike"] = (
        (df["Delivery %"] >= threshold)
        & (df["Delivery %"] >= df["Prior 20D delivery %"] * uplift)
    )
    df["Delivery confirmed"] = (
        df["Delivery spike"]
        & (df["1W volume x"] >= min_volume) & (df["2W volume x"] >= min_volume)
        & (df["Volume"] > 0) & df["20D price breakout"]
    )
    return df


MAX_HOLDING_DAYS = 90
DEFAULT_HOLDING_DAYS = 30
SHORT_SWING_DAYS = 15
MAX_STRETCH_ATR = 3.0
CHASE_LIMIT_PCT = 3.0
DEFAULT_MIN_TURNOVER_CR = 10.0
RS_SHORT_SESSIONS, RS_LONG_SESSIONS = 63, 126
# Delivery charges (STT both sides, stamp duty, exchange/SEBI fees, GST, DP) and per-side slippage.
ROUND_TRIP_COST_PCT = 0.25
SLIPPAGE_PCT = 0.05
PRIOR_TRADES = 10
MIN_POOLED_TRADES = 30
RECENT_DAYS = 91
# A stop tighter than this is noise-level: normal intraday swings hit it and costs eat a big share of R.
MIN_STOP_ATR = 0.5
MIN_STOP_PCT = 1.0
# Total planned loss across all picks sized in one scan, as % of equity ("portfolio heat").
MAX_PORTFOLIO_RISK_PCT = 6.0
# An overnight open at or below this fraction of the prior close looks like an unadjusted split/bonus.
SPLIT_GAP_RATIO = 0.7
PASS_REASON = ("Market, relative strength, trend, setup, extension, delivery, volume, "
               "liquidity, risk checks and cash-capped sizing pass")


def _optional(value) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _trade_levels(close: float, reference: float, atr14: float, long_hold: bool, basis: str):
    """Entry, stop, 2R and 3R levels shared by the live plan and the historical replay."""
    if long_hold:
        atr_floor = close - 2 * atr14
        if math.isfinite(atr_floor) and atr_floor < reference:
            reference, basis = atr_floor, f"2x ATR14 below entry (wider than the {basis.lower()})"
    min_gap = max(MIN_STOP_ATR * atr14 if math.isfinite(atr14) else 0, close * MIN_STOP_PCT / 100)
    if close - reference < min_gap:
        reference = close - min_gap
        basis = (f"Minimum stop distance (max of {MIN_STOP_ATR:g}x ATR14 and {MIN_STOP_PCT:g}%), "
                 f"wider than the {basis.lower()}" if basis else "Minimum stop distance")
    entry = Decimal(str(close))
    stop = (Decimal(str(reference)) * Decimal("0.999")).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
    if not 0 < stop < entry:
        raise NSEError("The derived stop-loss is not strictly below the reference entry.")
    target2 = (entry + 2 * (entry - stop)).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    target3 = (entry + 3 * (entry - stop)).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    return float(entry), float(stop), float(target2), float(target3), basis


def _recent_breakouts(frame: pd.DataFrame, window: int = BREAKOUT_WINDOW) -> pd.DataFrame:
    """For each day, the latest clean breakout in the last `window` sessions (today included) whose
    closes have all stayed above both the broken 20-day high and the breakout candle low.
    A delivery-confirmed breakout is preferred over a newer unconfirmed one."""
    clean, confirmed = frame["Clean breakout"].tolist(), frame["Delivery breakout"].tolist()
    level = frame[["Resistance", "Low"]].max(axis=1).tolist()
    close = frame["Close"].tolist()
    ages, lows, oks = [], [], []
    for t in range(len(frame)):
        held = []
        for b in range(t, max(-1, t - window), -1):
            if clean[b] and min(close[b:t + 1]) > level[b]:
                held.append(b)
        pick = next((b for b in held if confirmed[b]), held[0] if held else None)
        ages.append(t - pick if pick is not None else math.nan)
        lows.append(float(frame["Low"].iloc[pick]) if pick is not None else math.nan)
        oks.append(bool(confirmed[pick]) if pick is not None else False)
    return pd.DataFrame({"Breakout age": ages, "Breakout low": lows, "Breakout confirmed": oks},
                        index=frame.index)


def chart_analysis(history: pd.DataFrame, threshold: float = 50, uplift: float = DEFAULT_DELIVERY_UPLIFT,
                   min_volume: float = DEFAULT_MIN_VOLUME,
                   holding_days: int = SHORT_SWING_DAYS, *, benchmark: pd.DataFrame | None = None,
                   min_turnover_cr: float = 0, max_stretch_atr: float = MAX_STRETCH_ATR,
                   max_distance: float | None = None,
                   ) -> tuple[pd.DataFrame, dict]:
    """Completed-candle rules; all support/resistance and volume baselines exclude today.

    Holds longer than SHORT_SWING_DAYS also need a rising weekly trend, a stop at least
    2x ATR14 below entry so normal volatility does not stop out early, and a 3R stretch target.
    `benchmark` (from market_trend) adds the point-in-time market filter and relative strength.
    `max_distance` adds the scanner's near-52-week-high screen as a per-day column, so the
    historical replay only takes signals the live screen would also have shown.
    """
    long_hold = holding_days > SHORT_SWING_DAYS
    required = {"Date", "Open", "High", "Low", "Close", "Volume", "Delivery %"}
    if not required.issubset(history.columns):
        raise NSEError(f"Chart history is missing {sorted(required - set(history.columns))}.")
    frame = history.sort_values("Date").drop_duplicates("Date", keep="last").reset_index(drop=True).copy()
    if len(frame) < 51:
        raise NSEError("At least 51 completed daily candles are required for rising 20/50-day EMAs.")
    numeric = frame[["Open", "High", "Low", "Close", "Volume"]]
    if not numeric.apply(lambda values: values.map(math.isfinite)).all().all() or (numeric <= 0).any().any():
        raise NSEError("Chart history has missing, nonpositive or nonfinite price/volume values.")
    if ((frame["Low"] > frame[["Open", "Close"]].min(axis=1))
            | (frame["High"] < frame[["Open", "Close"]].max(axis=1))).any():
        raise NSEError("Chart history has inconsistent OHLC prices.")
    frame = delivery_signals(frame, threshold, uplift, min_volume)
    frame["EMA20"] = ema(frame["Close"], 20)
    frame["EMA50"] = ema(frame["Close"], 50)
    frame["ATR14"] = atr(frame["High"], frame["Low"], frame["Close"], 14).to_numpy()
    frame["Stretch (ATR)"] = (frame["Close"] - frame["EMA20"]) / frame["ATR14"]
    frame["Not extended"] = frame["Stretch (ATR)"] <= max_stretch_atr
    frame["Avg value (₹ cr)"] = (frame["Close"] * frame["Volume"]).rolling(20, min_periods=20).mean() / 1e7
    frame["Liquid"] = (frame["Avg value (₹ cr)"] >= min_turnover_cr) if min_turnover_cr > 0 else True
    if max_distance is not None:
        # Fetched history is ~1 year, so early rows see a shorter look-back (a lower, more lenient high).
        high52 = frame["High"].rolling(252, min_periods=1).max()
        frame["Below 52W high %"] = (high52 - frame["Close"]) / high52 * 100
        frame["Near high"] = frame["Below 52W high %"].between(0, max_distance)
    if benchmark is not None:
        bench = benchmark[["Date", "Close", "Market uptrend"]].rename(columns={"Close": "NIFTY close"})
        frame = frame.merge(bench, on="Date", how="left")
        frame["Market uptrend"] = frame["Market uptrend"].eq(True)
        for label, sessions in (("RS 3M %", RS_SHORT_SESSIONS), ("RS 6M %", RS_LONG_SESSIONS)):
            frame[label] = (frame["Close"] / frame["Close"].shift(sessions)
                            - frame["NIFTY close"] / frame["NIFTY close"].shift(sessions)) * 100
        # Listings younger than six months are judged on three-month strength alone.
        frame["RS passed"] = (frame["RS 3M %"] > 0) & ((frame["RS 6M %"] > 0) | frame["RS 6M %"].isna())
    weekly = frame.set_index("Date")["Close"].resample("W-FRI").last().dropna()
    # A week-to-date close above a rising 10-week EMA is equivalent to closing above the
    # prior completed week's EMA; evaluating it per day keeps the historical replay lookahead-free.
    prior_week_ema = ema(weekly, 10).shift()
    week = frame["Date"].dt.to_period("W-FRI").dt.end_time.dt.normalize()
    frame["Weekly trend"] = frame["Close"].to_numpy() > week.map(prior_week_ema).to_numpy(dtype=float)
    weekly_trend = bool(frame["Weekly trend"].iloc[-1])
    frame["Resistance"] = frame["High"].shift().rolling(20).max()
    frame["Prior 20D volume"] = frame["Volume"].shift().rolling(20).mean()
    frame["Trend aligned"] = (
        (frame["Close"] > frame["EMA20"]) & (frame["Close"] > frame["EMA50"])
        & (frame["EMA20"] > frame["EMA20"].shift())
        & (frame["EMA50"] > frame["EMA50"].shift())
    )
    frame["Clean breakout"] = frame["20D price breakout"] & (frame["Close"] > frame["Open"])
    frame["Delivery breakout"] = frame["Delivery confirmed"] & frame["Clean breakout"]
    frame = frame.join(_recent_breakouts(frame))
    frame["Recent accumulation"] = (
        frame["Clean breakout"].shift().rolling(ACCUMULATION_WINDOW, min_periods=1).max().eq(1)
    )
    frame["Low-volume pullback"] = (
        frame["Low"].between(frame["EMA20"] * 0.99, frame["EMA20"] * 1.01)
        & (frame["Close"] > frame["EMA20"])
        & (frame["Volume"] <= frame["Prior 20D volume"] * 0.8)
        & frame["Recent accumulation"]
    )
    last = frame.iloc[-1]
    if not math.isfinite(last["Delivery %"]) or not math.isfinite(last["Prior 20D delivery %"]):
        raise NSEError("Delivery data is incomplete for the latest candle or its prior 20-session baseline.")
    breakout = math.isfinite(last["Breakout age"])
    pullback = bool(last["Low-volume pullback"]) and not breakout
    setup = "Breakout" if breakout else "20 EMA pullback" if pullback else "None"
    signal = frame.iloc[-1 - int(last["Breakout age"])] if breakout else last
    summary = {
        "Analysis date": last["Date"].date().isoformat(),
        "Close": float(last["Close"]), "EMA20": float(last["EMA20"]), "EMA50": float(last["EMA50"]),
        "Trend passed": bool(last["Trend aligned"]), "Setup": setup,
        "Signal date": signal["Date"].date().isoformat() if setup != "None" else None,
        "Resistance": float(last["Resistance"]),
        # Breakout volume and delivery are judged on the breakout candle, which may be up to 4 sessions old.
        "Delivery %": float(signal["Delivery %"]),
        "20D delivery %": float(signal["Prior 20D delivery %"]),
        "1W volume x": float(signal["1W volume x"]), "2W volume x": float(signal["2W volume x"]),
        "Volume passed": bool(signal["1W volume x"] >= min_volume and signal["2W volume x"] >= min_volume)
                         if not pullback else True,
        "Delivery passed": bool(signal["Delivery spike"]) if not pullback else True,
        "Hold mode": f"Up to {holding_days}-day hold" if long_hold else "Short swing",
        "Weekly trend passed": weekly_trend, "ATR14": float(last["ATR14"]),
        "Stretch (ATR)": _optional(last["Stretch (ATR)"]),
        "Extension passed": bool(last["Not extended"]),
        "Avg value (₹ cr)": _optional(last["Avg value (₹ cr)"]),
        "Liquidity passed": bool(last["Liquid"]),
        "Market passed": bool(last["Market uptrend"]) if benchmark is not None else None,
        "RS 3M %": _optional(last["RS 3M %"]) if benchmark is not None else None,
        "RS 6M %": _optional(last["RS 6M %"]) if benchmark is not None else None,
        "RS passed": bool(last["RS passed"]) if benchmark is not None else None,
        "Entry": None, "Stop": None, "Target 2R": None, "Target 3R": None,
        "Stop reference": None, "Exit plan": None,
    }
    if setup != "None":
        reference = float(last["Breakout low"]) if breakout else float(frame.tail(5)["Low"].min())
        basis = (f"Breakout candle low ({summary['Signal date']})" if breakout
                 else "Recent 5-session swing low")
        entry, stop, target, stretch, basis = _trade_levels(
            float(last["Close"]), reference, float(last["ATR14"]), long_hold, basis)
        summary.update({"Entry": entry, "Stop": stop, "Target 2R": target, "Stop reference": basis})
        if long_hold:
            summary.update({
                "Target 3R": stretch,
                "Exit plan": "Book profit at Target 2R, or move the stop to entry and hold for Target 3R. "
                             f"Exit if the stop is hit or by day {holding_days}.",
            })
        else:
            summary["Exit plan"] = f"Book profit at Target 2R. Exit if the stop is hit or by day {holding_days}."
    return frame, summary


def historical_hit_rate(frame: pd.DataFrame, holding_days: int = SHORT_SWING_DAYS, *,
                        cost_pct: float = ROUND_TRIP_COST_PCT, slippage_pct: float = SLIPPAGE_PCT,
                        chase_limit: float = CHASE_LIMIT_PCT) -> tuple[pd.DataFrame, dict]:
    """Replay past full-rule signals on an analyzed frame, one trade at a time.

    A signal buys at the next session's open (you only see the signal after the close). The stop
    comes from the signal candle's structure and the 2R target from the actual fill. Opens at or
    below the stop, or more than `chase_limit`% above the signal close, are skipped. R is after
    round-trip charges and slippage. A candle touching both levels counts as stopped."""
    long_hold = holding_days > SHORT_SWING_DAYS
    has_breakout = frame["Breakout age"].notna()
    signal = frame["Trend aligned"] & (
        frame["Breakout confirmed"] | (frame["Low-volume pullback"] & ~has_breakout))
    if long_hold:
        signal &= frame["Weekly trend"]
    for column in ("Market uptrend", "RS passed", "Not extended", "Liquid", "Near high", "Sector uptrend"):
        if column in frame:
            signal &= frame[column].eq(True)
    trades, skipped, next_free, last = [], 0, 0, len(frame) - 1
    for i in [i for i, flag in enumerate(signal.tolist()) if flag]:
        if i < next_free or i >= last:
            continue
        row = frame.iloc[i]
        breakout = bool(has_breakout.iloc[i])
        reference = (float(row["Breakout low"]) if breakout
                     else float(frame["Low"].iloc[max(0, i - 4):i + 1].min()))
        try:
            _, stop, _, _, _ = _trade_levels(
                float(row["Close"]), reference, float(row["ATR14"]), long_hold, "")
        except NSEError:
            continue
        entry_bar = frame.iloc[i + 1]
        entry = float(entry_bar["Open"])
        if entry <= stop or entry > float(row["Close"]) * (1 + chase_limit / 100):
            skipped += 1
            continue
        fill = Decimal(str(entry))
        target = float((fill + 2 * (fill - Decimal(str(stop)))).quantize(Decimal("0.01"), rounding=ROUND_CEILING))
        window_end = entry_bar["Date"] + pd.Timedelta(days=holding_days)
        outcome, exit_price, j = None, None, i + 1
        while j <= last and frame["Date"].iloc[j] <= window_end:
            bar = frame.iloc[j]
            if bar["Low"] <= stop:
                outcome, exit_price = "Stopped", min(float(bar["Open"]), stop)
                break
            if bar["High"] >= target:
                outcome, exit_price = "Hit 2R", max(float(bar["Open"]), target)
                break
            j += 1
        if outcome is None:
            if j > last and frame["Date"].iloc[last] < window_end:
                outcome, j = "Still open", last
            else:
                j -= 1
                outcome, exit_price = "Time exit", float(frame["Close"].iloc[j])
        r_multiple = None
        if exit_price is not None:
            buy, sell = entry * (1 + slippage_pct / 100), exit_price * (1 - slippage_pct / 100)
            r_multiple = (sell - buy - entry * cost_pct / 100) / (entry - stop)
        trades.append({
            "Signal date": row["Date"].date().isoformat(),
            "Setup": "Breakout" if breakout else "20 EMA pullback",
            "Entry date": entry_bar["Date"].date().isoformat(),
            "Entry": entry, "Stop": stop, "Target 2R": target, "Outcome": outcome,
            "Exit date": frame["Date"].iloc[j].date().isoformat() if exit_price is not None else None,
            "Exit price": exit_price, "R": r_multiple,
            "Days held": (frame["Date"].iloc[j] - entry_bar["Date"]).days if exit_price is not None else None,
        })
        next_free = j + 1
    columns = ["Signal date", "Setup", "Entry date", "Entry", "Stop", "Target 2R", "Outcome",
               "Exit date", "Exit price", "R", "Days held"]
    table = pd.DataFrame(trades, columns=columns)
    closed = table[table["Outcome"] != "Still open"]
    count = len(closed)
    stats = {
        "Past signals": count,
        "2R hit rate %": float((closed["Outcome"] == "Hit 2R").mean() * 100) if count else None,
        "Avg R": float(closed["R"].mean()) if count else None,
        "Skipped signals": skipped,
    }
    return table, stats


def pooled_backtest(trades_by_symbol: dict[str, pd.DataFrame], as_of: date) -> dict:
    """Pool closed replay trades across every analyzed stock; one stock's handful of trades is noise."""
    frames = [table.assign(Symbol=symbol) for symbol, table in trades_by_symbol.items() if not table.empty]
    closed = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=["Outcome", "R", "Exit date"])
    closed = closed[closed["Outcome"] != "Still open"]
    count = len(closed)

    def _avg(part: pd.DataFrame) -> float | None:
        return float(part["R"].mean()) if len(part) else None

    recent = pd.to_datetime(closed["Exit date"]) >= pd.Timestamp(as_of - timedelta(days=RECENT_DAYS))
    return {
        "Trades": count,
        "Stocks": int(closed["Symbol"].nunique()) if count else 0,
        "2R hit rate %": float((closed["Outcome"] == "Hit 2R").mean() * 100) if count else None,
        "Avg R": _avg(closed),
        "Recent trades": int(recent.sum()), "Recent avg R": _avg(closed[recent]),
        "Earlier trades": int((~recent).sum()), "Earlier avg R": _avg(closed[~recent]),
    }


def expected_r(avg_r: float | None, count: int, pooled_avg: float | None, prior: int = PRIOR_TRADES) -> float | None:
    """Shrink a stock's few-trade average toward the universe average so small samples don't dominate."""
    if pooled_avg is None:
        return None
    if not count or avg_r is None:
        return pooled_avg
    return (count * avg_r + prior * pooled_avg) / (count + prior)


def expected_eod_session(index_stamp: str, previous_day: str | None, now: datetime) -> date:
    """Use exchange session metadata rather than assuming yesterday was a trading day."""
    stamp = _parse_nse_date(index_stamp)
    if not stamp:
        raise NSEError("The NSE index session date is missing.")
    session = date.fromisoformat(stamp)
    if session > now.date():
        raise NSEError("NSE returned a future session date.")
    if session == now.date() and now.time() < time(18):
        previous = _parse_nse_date(previous_day)
        if not previous or date.fromisoformat(previous) >= session:
            raise NSEError("NSE's previous trading session could not be verified.")
        return date.fromisoformat(previous)
    return session


def live_entry_check(price: float, entry: float | None, stop: float | None,
                     chase_limit: float = CHASE_LIMIT_PCT) -> tuple[float | None, str]:
    """Compare the live quote with a completed-candle plan; the plan can be stale intraday."""
    if entry is None or stop is None:
        return None, "No trade plan"
    if not math.isfinite(price) or price <= 0:
        return None, "Live quote unavailable"
    gap = (price - entry) / entry * 100
    if price <= stop:
        return gap, "Below stop - setup invalidated"
    if gap > chase_limit:
        return gap, f"Extended >{chase_limit:g}% above entry"
    return gap, "Within entry zone"


def _load_market(client: NSEClient, expected: date, now: datetime, result: dict):
    """Fetch NIFTY 50 history for the market filter; returns (benchmark frame, error message)."""
    benchmark, market_error = None, None
    try:
        bench = completed_history(
            client.index_history(BENCHMARK, now.date() - timedelta(days=BENCHMARK_DAYS), now.date()), now)
        if bench.empty or bench.iloc[-1]["Date"].date() != expected:
            raise NSEError(f"{BENCHMARK} history does not match expected completed session {expected}.")
        benchmark = market_trend(bench)
        last = benchmark.iloc[-1]
        result["market"] = {"Date": last["Date"].date().isoformat(), "Close": float(last["Close"]),
                            "EMA50": float(last["EMA50"]), "EMA200": float(last["EMA200"]),
                            "Uptrend": bool(last["Market uptrend"])}
        if not result["market"]["Uptrend"]:
            result["warnings"].append(
                f"{BENCHMARK} is not in an uptrend (close above rising 50-day EMA and 200-day EMA). "
                "New swing entries are on hold; stocks are shown as WATCH.")
    except NSEError as exc:
        market_error = f"{BENCHMARK} market filter unavailable: {exc}"
        result["warnings"].append(market_error)
    return benchmark, market_error


def _analyze_quotes(client: NSEClient, quotes: list[dict], result: dict, *, expected: date,
                    benchmark: pd.DataFrame | None, market_error: str | None, threshold: float,
                    uplift: float, min_volume: float, holding_days: int, min_turnover_cr: float,
                    max_stretch_atr: float, account: float, cash: float, risk_pct: float,
                    entry_date: date, now: datetime, progress=None, max_distance: float | None = None,
                    sector_trends: dict[str, pd.Series] | None = None) -> None:
    """Run every chart, market, liquidity and risk rule on each quote, then rank the results."""
    summaries = []
    sector_trends = sector_trends or {}
    for position, quote in enumerate(quotes, 1):
        symbol = quote["Symbol"]
        if progress:
            progress(position, len(quotes), f"Analyzing {symbol}: chart, delivery and regulatory risk")
        detail = {"history": pd.DataFrame(), "errors": []}
        row = {"Symbol": symbol, "Indices": quote["Indices"], "Latest quote": quote["Price"],
               "Day %": quote["Day %"],
               "Below high %": quote["Below high %"], "Analysis date": None, "Setup": "Unverified",
               "Signal date": None,
               "Trend passed": False, "Weekly trend passed": False,
               "Volume passed": False, "Delivery passed": False,
               "Live vs entry %": None, "Live check": None,
               "Quantity": None, "Entry": None, "Stop": None, "Target 2R": None, "Target 3R": None,
               "Exit plan": None, "Past signals": None, "2R hit rate %": None, "Avg R": None,
               "Skipped signals": None, "Expected R": None,
               "Stretch (ATR)": None, "Extension passed": False,
               "Avg value (₹ cr)": None, "Liquidity passed": False,
               "Market passed": None, "RS 3M %": None, "RS 6M %": None, "RS passed": None}
        if market_error:
            detail["errors"].append(market_error)
        notes = []
        try:
            start = now.date() - timedelta(days=370)
            history = completed_history(client.history(symbol, start, now.date()), now)
            if history.empty or history.iloc[-1]["Date"].date() != expected:
                raise NSEError(f"Latest history does not match expected completed session {expected}.")
            if "Symbol" in history and set(history["Symbol"]) != {symbol}:
                raise NSEError("NSE history contains a different stock symbol.")
            actions_error = None
            try:
                actions = client.split_factors(symbol, start, now.date())
            except NSEError as exc:
                actions, actions_error = [], str(exc)
            history = adjust_for_splits(history, actions)
            notes.extend(f"Prices before {day.isoformat()} adjusted for a split/bonus (÷{factor:g})"
                         for day, factor in actions)
            gap = unadjusted_gap(history)
            if gap:
                raise NSEError(f"Possible unadjusted split/bonus: {gap}; indicators would be distorted"
                               + (f" (corporate actions unavailable: {actions_error})" if actions_error else ""))
            frame, analysis = chart_analysis(
                history, threshold, uplift, min_volume, holding_days, benchmark=benchmark,
                min_turnover_cr=min_turnover_cr, max_stretch_atr=max_stretch_atr, max_distance=max_distance)
            sector = next((s for s in str(quote["Indices"]).split(", ") if s in sector_trends), None)
            if sector:
                frame = attach_sector_trend(frame, sector_trends[sector])
            detail["history"] = frame
            row.update(analysis)
            detail["backtest"], hit_rate = historical_hit_rate(frame, holding_days)
            row.update(hit_rate)
            if analysis["Setup"] != "None" and account > 0:
                plan = execution_risk_plan(account, cash, risk_pct, row["Entry"], row["Stop"], row["Target 2R"])
                row.update(plan)
        except NSEError as exc:
            detail["errors"].append(str(exc))
        row["Live vs entry %"], row["Live check"] = live_entry_check(quote["Price"], row["Entry"], row["Stop"])
        risk = client.risk(symbol, entry_date, holding_days)
        row.update({"Surveillance": risk["Surveillance"], "Events": risk["Events"],
                    "Info flags": risk.get("Info flags")})
        if risk.get("Minor events"):
            notes.append(f"Ex-dividend in the holding window, not excluded: {risk['Minor events']}. "
                         "The price drops by the dividend that day; keep it in mind near the stop")
        detail["risk"] = risk
        detail["errors"].extend(risk["errors"])
        required = ["Trend passed", "Volume passed", "Delivery passed"]
        if holding_days > SHORT_SWING_DAYS:
            required.append("Weekly trend passed")
        reasons = []
        if detail["errors"]:
            status = "UNVERIFIED"
            reasons.extend(detail["errors"])
        elif risk["Surveillance"] != "No indicator reported" or risk["Events"] != "No scheduled events reported":
            status = "EXCLUDED"
            reasons.append("Surveillance restriction or scheduled corporate event in the holding window")
        elif not row["Liquidity passed"]:
            status = "EXCLUDED"
            value = row["Avg value (₹ cr)"]
            reasons.append(f"Thinly traded: 20-day average traded value "
                           f"{'unknown' if value is None else f'₹{value:,.1f} cr'} is below ₹{min_turnover_cr:g} cr")
        elif (not all(row[key] for key in required) or row["Setup"] == "None"
              or not row["Market passed"] or not row["RS passed"] or not row["Extension passed"]):
            status = "WATCH"
            if not row["Market passed"]:
                reasons.append(f"{BENCHMARK} is not in an uptrend; wait for the market")
            if not row["RS passed"]:
                reasons.append(f"Not outperforming {BENCHMARK} over 3 months (and 6 months)")
            if not row["Extension passed"]:
                stretch = row["Stretch (ATR)"]
                reasons.append(f"Extended {'an unknown' if stretch is None else f'{stretch:.1f}'} ATR above EMA20 "
                               f"(limit {max_stretch_atr:g}); wait for a pullback")
            if not row["Trend passed"]:
                reasons.append("Price/EMA trend is not aligned")
            if "Weekly trend passed" in required and not row["Weekly trend passed"]:
                reasons.append(f"Weekly close is not above a rising 10-week EMA, needed for a {holding_days}-day hold")
            if row["Setup"] == "None":
                reasons.append(f"No breakout in the last {BREAKOUT_WINDOW} sessions that still holds, "
                               "and no low-volume EMA20 pullback")
            else:
                if not row["Volume passed"]:
                    reasons.append(f"Breakout-day volume is below {min_volume:g}x the 1W/2W averages")
                if not row["Delivery passed"]:
                    reasons.append("Breakout-day delivery is below the minimum or its 20-day average")
        elif not row["Quantity"]:
            status = "FILTERS PASS / NO SIZE"
            reasons.append("Account equity, available cash or risk budget does not permit a sized position")
        else:
            status = "PASSES FILTERS"
            reasons.append(PASS_REASON)
        if row["Info flags"]:
            reasons.append(f"NSE informational flag (not a trading restriction): {row['Info flags']}")
        reasons.extend(notes)
        row.update({"Status": status, "Reasons": "; ".join(reasons)})
        detail["summary"] = row
        result["details"][symbol] = detail
        summaries.append(row)
    result["analyzed_count"] = len(summaries)
    universe = pooled_backtest(
        {symbol: detail["backtest"] for symbol, detail in result["details"].items() if "backtest" in detail},
        now.date())
    result["universe"] = universe
    # Too few pooled trades would make one stock's result the baseline for every stock.
    pooled_avg = universe["Avg R"] if universe["Trades"] >= MIN_POOLED_TRADES else None
    if summaries and pooled_avg is None:
        result["warnings"].append(
            f"Only {universe['Trades']} closed past trades across analyzed stocks; Expected R needs at least "
            f"{MIN_POOLED_TRADES}. Analyze more stocks for a ranking based on track record.")
    if summaries:
        for row in summaries:
            row["Expected R"] = expected_r(row["Avg R"], row["Past signals"] or 0, pooled_avg)
        ranked = _rank(summaries)
        if account > 0:
            result["allocation"] = _allocate_cash(
                [summaries[i] for i in ranked.index], account, cash, risk_pct)
            ranked = _rank(summaries)
        result["results"] = ranked.reset_index(drop=True)


_STATUS_ORDER = {"PASSES FILTERS": 0, "FILTERS PASS / NO SIZE": 1, "WATCH": 2, "EXCLUDED": 3, "UNVERIFIED": 4}


def _rank(summaries: list[dict]) -> pd.DataFrame:
    """Status, then Expected R, then 3-month RS; the index keeps each row's position in `summaries`."""
    table = pd.DataFrame(summaries)
    table["_order"] = table["Status"].map(_STATUS_ORDER)
    table["_expected"] = pd.to_numeric(table["Expected R"], errors="coerce")
    table["_rs"] = pd.to_numeric(table["RS 3M %"], errors="coerce")
    return (table.sort_values(["_order", "_expected", "_rs", "Below high %"],
                              ascending=[True, False, False, True], na_position="last", kind="stable")
            .drop(columns=["_order", "_expected", "_rs"]))


def _allocate_cash(ranked_rows: list[dict], account: float, cash: float, risk_pct: float) -> dict:
    """Size passing picks best-first against shared cash and a total-risk cap, so the shortlist
    never needs more money or risk than the account has. Updates rows in place."""
    remaining, heat = Decimal(str(cash)), Decimal("0")
    cap = Decimal(str(account)) * Decimal(str(MAX_PORTFOLIO_RISK_PCT)) / 100
    sized = 0
    for row in ranked_rows:
        if row["Status"] != "PASSES FILTERS":
            continue
        plan = execution_risk_plan(account, float(remaining), risk_pct, row["Entry"], row["Stop"], row["Target 2R"])
        reason = None
        if not plan["Quantity"]:
            reason = (f"Available cash is already committed to {sized} higher-ranked pick(s)" if sized
                      else "Account equity, available cash or risk budget does not permit a sized position")
        elif heat + Decimal(str(plan["Planned risk"])) > cap:
            reason = (f"Total planned risk would exceed the {MAX_PORTFOLIO_RISK_PCT:g}% portfolio cap "
                      f"after {sized} higher-ranked pick(s)")
        if reason:
            row.update(execution_risk_plan(account, 0, risk_pct, row["Entry"], row["Stop"], row["Target 2R"]))
            rest = [r for r in row["Reasons"].split("; ") if r != PASS_REASON]
            row.update({"Status": "FILTERS PASS / NO SIZE", "Reasons": "; ".join([reason, *rest])})
            continue
        row.update(plan)
        remaining -= Decimal(str(plan["Capital required"]))
        heat += Decimal(str(plan["Planned risk"]))
        sized += 1
    return {"Sized picks": sized, "Capital committed": float(Decimal(str(cash)) - remaining),
            "Cash left": float(remaining), "Total planned risk": float(heat),
            "Total risk %": float(heat / Decimal(str(account)) * 100),
            "Risk cap %": MAX_PORTFOLIO_RISK_PCT}


def run_automated_scan(
    client: NSEClient, *, scope: str = "Leading sectors", sector_count: int = 3,
    chosen_sectors: list[str] | tuple[str, ...] = (), max_stocks: int = 20, max_distance: float = 5, min_volume: float = DEFAULT_MIN_VOLUME,
    threshold: float = 50, uplift: float = DEFAULT_DELIVERY_UPLIFT,
    account: float = 0, cash: float = 0, risk_pct: float = 1,
    entry_date: date | None = None, holding_days: int = SHORT_SWING_DAYS,
    min_turnover_cr: float = DEFAULT_MIN_TURNOVER_CR, max_stretch_atr: float = MAX_STRETCH_ATR,
    now: datetime | None = None, progress=None,
) -> dict:
    now = (now or datetime.now(IST)).astimezone(IST)
    entry_date = entry_date or now.date()
    if scope not in SCAN_SCOPES:
        raise NSEError("Select leading sectors, chosen sectors or NIFTY 500.")
    if not 1 <= max_stocks <= 500 or sector_count not in SECTOR_COUNTS:
        raise NSEError("Choose 1-5 sectors and an analysis limit from 1 to 500 stocks.")
    chosen_sectors = list(dict.fromkeys(chosen_sectors or ()))
    if scope == "Chosen sectors" and not 1 <= len(chosen_sectors) <= MAX_CHOSEN_SECTORS:
        raise NSEError(f"Pick 1-{MAX_CHOSEN_SECTORS} sectors to scan.")
    if not 3 <= holding_days <= MAX_HOLDING_DAYS or entry_date < now.date():
        raise NSEError(f"Choose an entry date today or later and a 3-{MAX_HOLDING_DAYS}-day holding window.")
    if not all(math.isfinite(x) for x in (account, cash, risk_pct)) or account < 0 or cash < 0 or not 1 <= risk_pct <= 2:
        raise NSEError("Account/cash amounts must be nonnegative and per-trade risk must be 1-2%.")
    if not (2 <= max_distance <= 5 and 1.5 <= min_volume <= 20
            and 45 <= threshold <= 100 and math.isfinite(uplift) and uplift >= 1):
        raise NSEError("Use a 2-5% high-distance filter, 1.5-20x volume, 45-100% delivery and uplift of at least 1x.")
    if not (math.isfinite(min_turnover_cr) and 0 <= min_turnover_cr <= 1000
            and math.isfinite(max_stretch_atr) and 1 <= max_stretch_atr <= 10):
        raise NSEError("Use a 0-1000 crore minimum traded value and a 1-10 ATR stretch limit.")
    sectors, stamp = client.indices()
    expected = expected_eod_session(stamp, client.index_dates.get("previousDay"), now)
    positive = sectors[(sectors["Day %"] > 0) & (sectors["30D %"] > 0)]["Index"]
    trend_cache: dict[str, bool | None] = {}

    def trend(index: str) -> bool | None:
        if index not in trend_cache:
            if progress:
                progress(0, 0, f"Checking {index} trend")
            try:
                trend_cache[index] = sector_uptrend(client, index, now.date())
            except NSEError:
                trend_cache[index] = None
        return trend_cache[index]

    missing, downtrend = [], []
    if scope == "Chosen sectors":
        known = set(sectors["Index"])
        selected = [s for s in chosen_sectors if s in known]
        missing = [s for s in chosen_sectors if s not in known]
    elif scope == "Leading sectors":
        # A single big up day is not leadership: also require price above EMA20 and EMA50.
        selected = []
        for index in positive:
            if len(selected) == sector_count:
                break
            if trend(index) is False:
                downtrend.append(index)
            else:
                selected.append(index)
    else:
        selected = ["NIFTY 500"]
    unverified = [s for s in selected if scope != "NIFTY 500" and trend(s) is None]
    result = {
        "sectors": sectors, "selected": selected, "sector_timestamp": stamp,
        "expected_eod": expected.isoformat(), "created_ist": now.isoformat(timespec="seconds"),
        "results": pd.DataFrame(), "details": {}, "warnings": [], "audit": client.audit,
        "eligible_count": 0, "analyzed_count": 0, "deferred_count": 0,
        "preopen": pd.DataFrame(), "preopen_timestamp": None,
        "market": None, "breadth": client.breadth, "universe": None, "allocation": None,
    }
    if missing:
        result["warnings"].append(f"Not found in the NSE index feed, skipped: {', '.join(missing)}.")
    if downtrend:
        result["warnings"].append(
            f"Skipped despite positive day/30-day returns because the index is below its 20/50-day averages: "
            f"{', '.join(downtrend)}.")
    if unverified:
        result["warnings"].append(f"Sector trend could not be verified (NSE index history unavailable): "
                                  f"{', '.join(unverified)}.")
    if scope == "Chosen sectors":
        weak = [s for s in selected if s not in set(positive)]
        if weak:
            result["warnings"].append(
                f"Not positive on both day and 30-day: {', '.join(weak)}. Breakouts there fight the sector trend.")
        below = [s for s in selected if trend(s) is False]
        if below:
            result["warnings"].append(
                f"Below its 20/50-day averages (not in an uptrend): {', '.join(below)}.")
    if not selected:
        result["warnings"].append("None of the chosen sectors were found. No stocks were selected."
                                  if scope == "Chosen sectors" else
                                  "No sector is positive on both horizons and in an uptrend. No stocks were selected.")
        return result
    benchmark, market_error = _load_market(client, expected, now, result)
    constituents, stamps = {}, {"Indices": stamp}
    for index in selected:
        if progress:
            progress(0, 0, f"Loading {index} constituents")
        constituents[index], stamps[index] = client.equities(index)
    require_same_session(stamps)
    gainers = []
    try:
        gainers, volume_stamp = client.volume()
        require_same_session({**stamps, "Volume gainers": volume_stamp})
    except NSEError as exc:
        gainers = []
        result["warnings"].append(f"Live volume feed unavailable: {exc}. Volume will be calculated from NSE daily history.")
    # A red pullback day must not be excluded before its chart is evaluated.
    near, _ = screen_candidates(constituents, gainers, max_distance, min_volume, positive_only=False)
    near = near.sort_values(["2W volume x", "Below high %"], ascending=[False, True], na_position="last")
    result["near"] = near
    result["eligible_count"] = len(near)
    targets = near.head(max_stocks)
    result["deferred_count"] = len(near) - len(targets)
    if result["deferred_count"]:
        result["warnings"].append(f"{result['deferred_count']} near-high stocks were not analyzed because of the selected limit.")
    try:
        rows, pre_stamp = client.preopen()
        require_same_session({**stamps, "Pre-open": pre_stamp})
        symbols = {r.get("symbol") for rows_ in constituents.values() for r in rows_}
        result["preopen"] = preopen_candidates(rows, symbols, 100000)
        result["preopen_timestamp"] = pre_stamp
    except NSEError as exc:
        result["warnings"].append(f"Pre-open context unavailable: {exc}")
    sector_trends, no_trend = {}, []
    if scope != "NIFTY 500":
        for index in selected:
            if progress:
                progress(0, 0, f"Loading {index} history for the backtest sector filter")
            try:
                series = sector_trend_series(client, index, now.date() - timedelta(days=BENCHMARK_DAYS), now.date())
            except NSEError:
                series = None
            if series is None:
                no_trend.append(index)
            else:
                sector_trends[index] = series
    if no_trend:
        result["warnings"].append(
            f"Sector history unavailable for {', '.join(no_trend)}: the backtest behind Expected R "
            "could not apply the sector-uptrend filter for stocks only in those indices.")
    _analyze_quotes(
        client, targets.to_dict("records"), result, expected=expected, benchmark=benchmark,
        market_error=market_error, threshold=threshold, uplift=uplift, min_volume=min_volume,
        holding_days=holding_days, min_turnover_cr=min_turnover_cr, max_stretch_atr=max_stretch_atr,
        account=account, cash=cash, risk_pct=risk_pct, entry_date=entry_date, now=now, progress=progress,
        max_distance=max_distance, sector_trends=sector_trends)
    return result


def run_symbol_scan(
    client: NSEClient, symbols: dict[str, float] | list[str], *, holding_days: int = 20,
    min_volume: float = DEFAULT_MIN_VOLUME, threshold: float = 50, uplift: float = DEFAULT_DELIVERY_UPLIFT,
    account: float = 0, cash: float = 0, risk_pct: float = 1, entry_date: date | None = None,
    min_turnover_cr: float = DEFAULT_MIN_TURNOVER_CR, max_stretch_atr: float = MAX_STRETCH_ATR,
    source: str = "Watchlist", now: datetime | None = None, progress=None,
) -> dict:
    """Apply the full swing rules to a given list of symbols (optionally mapped to a latest price)."""
    now = (now or datetime.now(IST)).astimezone(IST)
    entry_date = entry_date or now.date()
    prices = symbols if isinstance(symbols, dict) else dict.fromkeys(symbols, float("nan"))
    prices = {symbol_input(symbol): number(price) for symbol, price in prices.items()}
    if not 1 <= len(prices) <= 100:
        raise NSEError("Provide 1-100 symbols to analyze.")
    if not 3 <= holding_days <= MAX_HOLDING_DAYS or entry_date < now.date():
        raise NSEError(f"Choose an entry date today or later and a 3-{MAX_HOLDING_DAYS}-day holding window.")
    if not all(math.isfinite(x) for x in (account, cash, risk_pct)) or account < 0 or cash < 0 or not 1 <= risk_pct <= 2:
        raise NSEError("Account/cash amounts must be nonnegative and per-trade risk must be 1-2%.")
    if not (1.5 <= min_volume <= 20 and 45 <= threshold <= 100 and math.isfinite(uplift) and uplift >= 1):
        raise NSEError("Use 1.5-20x volume, 45-100% delivery and uplift of at least 1x.")
    if not (math.isfinite(min_turnover_cr) and 0 <= min_turnover_cr <= 1000
            and math.isfinite(max_stretch_atr) and 1 <= max_stretch_atr <= 10):
        raise NSEError("Use a 0-1000 crore minimum traded value and a 1-10 ATR stretch limit.")
    _, stamp = client.indices()
    expected = expected_eod_session(stamp, client.index_dates.get("previousDay"), now)
    result = {
        "selected": [source], "expected_eod": expected.isoformat(),
        "created_ist": now.isoformat(timespec="seconds"),
        "results": pd.DataFrame(), "details": {}, "warnings": [], "audit": client.audit,
        "analyzed_count": 0, "market": None, "breadth": client.breadth, "universe": None, "allocation": None,
    }
    benchmark, market_error = _load_market(client, expected, now, result)
    quotes = [{"Symbol": symbol, "Indices": source, "Price": price, "Day %": float("nan"),
               "Below high %": float("nan")} for symbol, price in prices.items()]
    _analyze_quotes(
        client, quotes, result, expected=expected, benchmark=benchmark,
        market_error=market_error, threshold=threshold, uplift=uplift, min_volume=min_volume,
        holding_days=holding_days, min_turnover_cr=min_turnover_cr, max_stretch_atr=max_stretch_atr,
        account=account, cash=cash, risk_pct=risk_pct, entry_date=entry_date, now=now, progress=progress)
    return result


def completed_history(df: pd.DataFrame, now: datetime | None = None) -> pd.DataFrame:
    now = (now or datetime.now(IST)).astimezone(IST)
    last = now.date() if now.time() >= time(18) else now.date() - timedelta(days=1)
    return df[df["Date"].dt.date <= last].copy()


def preopen_candidates(rows: list[dict], symbols: set[str], min_quantity: int) -> pd.DataFrame:
    out = []
    for row in rows:
        meta = row.get("metadata", {})
        if meta.get("symbol") not in symbols or meta.get("series") != "EQ":
            continue
        gap, qty = number(meta.get("pChange")), number(meta.get("finalQuantity"))
        if gap > 0 and qty >= min_quantity:
            out.append({"Symbol": meta["symbol"], "Gap %": gap, "Matched qty": qty,
                        "Indicative price": number(meta.get("iep")),
                        "Turnover": number(meta.get("totalTurnover"))})
    return pd.DataFrame(out, columns=["Symbol", "Gap %", "Matched qty", "Indicative price", "Turnover"]).sort_values(
        ["Turnover", "Gap %"], ascending=False)


def read_eod_report(content: bytes, filename: str) -> pd.DataFrame:
    if len(content) > 30_000_000:
        raise NSEError("Report exceeds the 30 MB limit.")
    if filename.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                csvs = [x for x in archive.infolist() if x.filename.lower().endswith(".csv")]
                if len(csvs) != 1 or csvs[0].file_size > 30_000_000:
                    raise NSEError("ZIP must contain exactly one CSV no larger than 30 MB.")
                content = archive.read(csvs[0])
        except zipfile.BadZipFile as exc:
            raise NSEError("Invalid report ZIP.") from exc
    try:
        df = normalize_history(pd.read_csv(io.BytesIO(content), encoding="utf-8-sig"))
    except (pd.errors.ParserError, pd.errors.EmptyDataError, UnicodeDecodeError) as exc:
        raise NSEError(f"Cannot read report CSV: {exc}") from exc
    if "Symbol" not in df:
        raise NSEError("A market-wide report must include the stock symbol.")
    return df


def download_eod_report(day: date) -> bytes:
    url = f"https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{day:%d%m%Y}.csv"
    try:
        response = requests.get(url, timeout=(5, 25), headers={"User-Agent": "Mozilla/5.0"})
        response.raise_for_status()
    except requests.RequestException as exc:
        raise NSEError(f"EOD report unavailable for {day} (holiday, unpublished or blocked): {exc}") from exc
    read_eod_report(response.content, "report.csv")
    return response.content
