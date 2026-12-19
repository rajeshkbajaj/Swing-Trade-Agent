"""
Upstox API v2 integration for the swing-trade agent.

What this gives you
-------------------
  * Live LTP (last traded price) quotes  -> feed the Paper Broker / scan with
    real broker prices instead of Yahoo's 15-min-delayed feed.
  * Account funds + positions + holdings -> sanity-check sizing against real
    available margin.
  * Order placement (guarded by a dry_run flag) -> optionally fire the agent's
    picks as real orders. OFF by default; you must explicitly pass dry_run=False.

Auth model (important)
----------------------
Upstox uses OAuth2 with a DAILY access token (expires ~03:30 IST next day). The
one-time-per-day flow is:

  1. Open the login URL (see `authorization_url()`), log in, approve.
  2. Upstox redirects to your redirect_uri with `?code=XXXX`.
  3. Exchange that code for an access token (`exchange_code_for_token`).
  4. Use the token for the rest of the day.

We persist the token to `.cache/upstox_token.json` so you only log in once per
day. Everything fails SOFT: if no token or the API errors, callers get None and
the app falls back to Yahoo -- the agent never breaks because the broker is down.

Setup: see UPSTOX_SETUP.md.
"""
from __future__ import annotations

import gzip
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

import requests

import config
import json_store

_BASE = "https://api.upstox.com/v2"
_CACHE_DIR = Path(__file__).parent / config.CACHE_DIR
_CACHE_DIR.mkdir(exist_ok=True, parents=True)
_TOKEN_FILE = _CACHE_DIR / "upstox_token.json"
_INSTRUMENTS_FILE = _CACHE_DIR / "upstox_nse_instruments.json"

# Upstox publishes a daily instruments master. NSE-only file keeps it small.
_INSTRUMENTS_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
_last_auth_error: str | None = None


def last_auth_error() -> str:
    """Reason the most recent `exchange_code_for_token` call failed."""
    return _last_auth_error or "unknown error"


# --------------------------------------------------------------- credentials
def _creds() -> tuple[str | None, str | None, str | None]:
    """
    Read Upstox credentials. Priority: environment variables, then config.py.
    Returns (api_key, api_secret, redirect_uri).
    """
    api_key = os.getenv("UPSTOX_API_KEY") or getattr(config, "UPSTOX_API_KEY", None)
    api_secret = os.getenv("UPSTOX_API_SECRET") or getattr(config, "UPSTOX_API_SECRET", None)
    redirect = (os.getenv("UPSTOX_REDIRECT_URI")
                or getattr(config, "UPSTOX_REDIRECT_URI", "http://localhost:8501"))
    return api_key, api_secret, redirect


def is_configured() -> bool:
    k, s, _ = _creds()
    return bool(k and s)


# --------------------------------------------------------------- token store
@dataclass
class Token:
    access_token: str
    issued_at: str   # ISO datetime

    def to_dict(self) -> dict:
        return {"access_token": self.access_token, "issued_at": self.issued_at}


def save_token(access_token: str) -> Token:
    tok = Token(access_token=access_token, issued_at=datetime.now().isoformat())
    json_store.write_json(_TOKEN_FILE, tok.to_dict(), indent=2)
    return tok


def load_token() -> Token | None:
    """
    Load today's token. Upstox tokens expire ~03:30 IST daily, so we treat a
    token issued on a previous calendar day as stale.
    """
    if not _TOKEN_FILE.exists():
        return None
    try:
        d = json.loads(_TOKEN_FILE.read_text())
        tok = Token(access_token=d["access_token"], issued_at=d["issued_at"])
    except Exception:
        return None
    try:
        issued = datetime.fromisoformat(tok.issued_at)
        # Stale if issued before today (simplest robust rule for a daily token).
        if issued.date() != datetime.now().date():
            return None
    except Exception:
        pass
    return tok


def clear_token() -> None:
    try:
        _TOKEN_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def has_valid_token() -> bool:
    return load_token() is not None


# --------------------------------------------------------------- oauth flow
def authorization_url(state: str = "swingagent") -> str | None:
    """Build the login URL the user opens in a browser to get an auth code."""
    api_key, _, redirect = _creds()
    if not api_key:
        return None
    q = urlencode({
        "response_type": "code",
        "client_id": api_key,
        "redirect_uri": redirect,
        "state": state,
    })
    return f"{_BASE}/login/authorization/dialog?{q}"


def exchange_code_for_token(code: str) -> Token | None:
    """
    Exchange the `code` (from the redirect URL) for an access token.
    Persists the token on success. Returns None on failure; `last_auth_error()`
    then explains why.
    """
    global _last_auth_error
    _last_auth_error = "Upstox API key / secret not configured"
    api_key, api_secret, redirect = _creds()
    if not (api_key and api_secret):
        return None
    _last_auth_error = None
    try:
        resp = requests.post(
            f"{_BASE}/login/authorization/token",
            headers={
                "accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "code": code.strip(),
                "client_id": api_key,
                "client_secret": api_secret,
                "redirect_uri": redirect,
                "grant_type": "authorization_code",
            },
            timeout=15,
        )
        try:
            data = resp.json()
        except Exception:
            data = {}
        token = data.get("access_token") if isinstance(data, dict) else None
        if token:
            return save_token(token)
        msgs = []
        if isinstance(data, dict):
            msgs = [e.get("message", "") for e in data.get("errors", []) if isinstance(e, dict)]
        _last_auth_error = (f"HTTP {resp.status_code}: "
                            + ("; ".join(m for m in msgs if m) or resp.text[:300]))
    except Exception as e:
        _last_auth_error = f"Request failed: {e}"
    return None


def _auth_headers() -> dict | None:
    tok = load_token()
    if tok is None:
        return None
    return {
        "accept": "application/json",
        "Authorization": f"Bearer {tok.access_token}",
    }


# --------------------------------------------------------------- instruments
def _download_instruments() -> list[dict] | None:
    try:
        resp = requests.get(_INSTRUMENTS_URL, timeout=30)
        raw = gzip.decompress(resp.content)
        return json.loads(raw)
    except Exception:
        return None


def _load_instruments(refresh: bool = False) -> dict[str, str]:
    """
    Build {TRADINGSYMBOL: instrument_key} for NSE equity. Cached daily on disk.
    Upstox instrument_key looks like "NSE_EQ|INE002A01018".
    """
    # Fresh enough cache?
    if _INSTRUMENTS_FILE.exists() and not refresh:
        try:
            age_h = (time.time() - _INSTRUMENTS_FILE.stat().st_mtime) / 3600.0
            if age_h < 24:
                return json.loads(_INSTRUMENTS_FILE.read_text())
        except Exception:
            pass

    data = _download_instruments()
    if not data:
        # Fall back to a possibly-stale cache if the download failed.
        if _INSTRUMENTS_FILE.exists():
            try:
                return json.loads(_INSTRUMENTS_FILE.read_text())
            except Exception:
                return {}
        return {}

    mapping: dict[str, str] = {}
    for row in data:
        try:
            seg = row.get("segment") or row.get("exchange") or ""
            itype = (row.get("instrument_type") or "").upper()
            # NSE cash equity only.
            if "NSE_EQ" not in str(row.get("instrument_key", "")) and seg not in ("NSE_EQ", "NSE"):
                continue
            if itype and itype not in ("EQ", "EQUITY"):
                continue
            tsym = (row.get("trading_symbol") or row.get("tradingsymbol")
                    or row.get("name") or "").upper()
            ikey = row.get("instrument_key")
            if tsym and ikey:
                mapping[tsym] = ikey
        except Exception:
            continue

    if mapping:
        try:
            json_store.write_json(_INSTRUMENTS_FILE, mapping)
        except Exception:
            pass
    return mapping


def instrument_key(symbol: str) -> str | None:
    """Map an NSE trading symbol (e.g. 'RELIANCE') to an Upstox instrument key."""
    return _load_instruments().get(symbol.upper())


# --------------------------------------------------------------- market data
def get_ltp(symbols: list[str]) -> dict[str, float]:
    """
    Return {SYMBOL: last_traded_price} for as many symbols as resolve + quote.
    Fails soft: unknown symbols / API errors are simply omitted.
    """
    headers = _auth_headers()
    if headers is None or not symbols:
        return {}
    inst_map = _load_instruments()
    # Resolve symbol -> instrument_key, keep a reverse map for parsing response.
    keys: list[str] = []
    key_to_sym: dict[str, str] = {}
    for s in symbols:
        k = inst_map.get(s.upper())
        if k:
            keys.append(k)
            key_to_sym[k] = s.upper()
    if not keys:
        return {}

    out: dict[str, float] = {}
    # Upstox LTP endpoint accepts a comma-separated list of instrument keys.
    # Batch to keep the URL length sane.
    for i in range(0, len(keys), 100):
        batch = keys[i:i + 100]
        try:
            resp = requests.get(
                f"{_BASE}/market-quote/ltp",
                headers=headers,
                params={"instrument_key": ",".join(batch)},
                timeout=15,
            )
            payload = resp.json().get("data", {}) or {}
        except Exception:
            continue
        # Response keys look like "NSE_EQ:RELIANCE" (symbol form), each with
        # {last_price, instrument_token}. Match on instrument_token when present.
        for _resp_key, val in payload.items():
            try:
                itok = val.get("instrument_token")
                price = float(val.get("last_price"))
                sym = key_to_sym.get(itok)
                if sym is None:
                    # Fallback: parse "NSE_EQ:SYMBOL".
                    sym = _resp_key.split(":")[-1].upper()
                out[sym] = price
            except Exception:
                continue
    return out


# --------------------------------------------------------------- historical candles
def get_daily_candles(symbol: str, days: int = 400):
    """
    Daily OHLCV for an NSE symbol from Upstox, shaped like the Yahoo frame used
    elsewhere (DatetimeIndex, columns Open/High/Low/Close/Volume, oldest first).
    Returns None on any problem (no token, unknown symbol, API error, too few
    bars) so callers can fall back to Yahoo.
    """
    headers = _auth_headers()
    if headers is None:
        return None
    ikey = instrument_key(symbol)
    if not ikey:
        return None
    from datetime import date, timedelta
    import pandas as pd

    to_d = date.today()
    from_d = to_d - timedelta(days=days)
    url = f"{_BASE}/historical-candle/{ikey}/day/{to_d.isoformat()}/{from_d.isoformat()}"
    try:
        resp = requests.get(url, headers=headers, timeout=15)
        candles = (resp.json().get("data") or {}).get("candles") or []
    except Exception:
        return None
    if len(candles) < 60:
        return None
    try:
        df = pd.DataFrame(candles, columns=["Date", "Open", "High", "Low", "Close", "Volume", "OI"])
        # Timestamps carry a +05:30 offset; keep the wall-clock IST date.
        df["Date"] = pd.to_datetime(df["Date"]).dt.tz_localize(None)
        df = df.drop(columns=["OI"]).set_index("Date").sort_index()
        for c in ("Open", "High", "Low", "Close", "Volume"):
            df[c] = pd.to_numeric(df[c], errors="coerce")
        return df.dropna(subset=["Close"])
    except Exception:
        return None


# --------------------------------------------------------------- account
def get_funds() -> dict | None:
    headers = _auth_headers()
    if headers is None:
        return None
    try:
        resp = requests.get(f"{_BASE}/user/get-funds-and-margin",
                            headers=headers, params={"segment": "SEC"}, timeout=15)
        return resp.json().get("data")
    except Exception:
        return None


# --------------------------------------------------------------- orders
def place_order(symbol: str, qty: int, side: str = "BUY",
                order_type: str = "MARKET", price: float = 0.0,
                product: str = "D", trigger_price: float = 0.0,
                tag: str = "swingagent", dry_run: bool = True) -> dict:
    """
    Place an equity order on Upstox.

    SAFETY: dry_run=True by default -> returns the payload WITHOUT sending.
    You must pass dry_run=False explicitly to transmit a real order.

    Args:
      side:        "BUY" | "SELL"
      order_type:  "MARKET" | "LIMIT" | "SL" | "SL-M"
      product:     "D" (delivery/CNC) | "I" (intraday) | "MTF"
      price:       required for LIMIT / SL
      trigger_price: required for SL / SL-M

    Returns a dict: {"ok": bool, "dry_run": bool, "payload": {...}, "response": {...}}.
    """
    ikey = instrument_key(symbol)
    if not ikey:
        return {"ok": False, "error": f"no instrument_key for {symbol}"}

    payload = {
        "quantity": int(qty),
        "product": product,
        "validity": "DAY",
        "price": float(price),
        "tag": tag,
        "instrument_token": ikey,
        "order_type": order_type,
        "transaction_type": side.upper(),
        "disclosed_quantity": 0,
        "trigger_price": float(trigger_price),
        "is_amo": False,
    }

    if dry_run:
        return {"ok": True, "dry_run": True, "payload": payload}

    headers = _auth_headers()
    if headers is None:
        return {"ok": False, "error": "no valid access token", "payload": payload}
    try:
        headers = {**headers, "Content-Type": "application/json"}
        resp = requests.post(f"{_BASE}/order/place", headers=headers,
                            data=json.dumps(payload), timeout=15)
        body = resp.json()
        ok = resp.status_code in (200, 201) and body.get("status") == "success"
        return {"ok": ok, "dry_run": False, "payload": payload, "response": body}
    except Exception as e:
        return {"ok": False, "error": str(e), "payload": payload}

