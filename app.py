"""
Streamlit dashboard for the Swing-Trade Agent.

Run with:
    streamlit run app.py
"""
from __future__ import annotations

import ssl_patch  # noqa: F401  -- disable TLS verify for corp-proxy envs

import json
import importlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

# Must be the FIRST Streamlit command — restores the full-width layout.
st.set_page_config(
    page_title="Swing-Trade Agent",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

import config
import nifty50_universe as nifty50_mod
# Streamlit reruns app.py but retains imported modules in sys.modules. Reload
# this small helper so edits to its fetcher/fallback take effect without a restart.
nifty50_mod = importlib.reload(nifty50_mod)
import user_settings

import data_cache
import json_store
import sector_lookup
import sector_trends
import watchlist as watchlist_mod
from chartink_client import fetch_chartink_symbols
from diagnostics import exception_summary, log_exception
from fno_list import FNO_SYMBOLS
from instrument_filter import filter_equities
from swing_scorer import (
    StockScore,
    analyze,
    prefetch_history,
)

# Where exported JSON/CSV artefacts are written.
OUTPUT_DIR = Path(__file__).resolve().parent / "output"
OUTPUT_DIR.mkdir(exist_ok=True)

# Saved settings (UI-tunable knobs) -- `S` is read by the sidebar widgets.
if "settings" not in st.session_state:
    st.session_state["settings"] = user_settings.load()
S = st.session_state["settings"]

# Session keys that are safe (JSON-serialisable) to persist across restarts.
_DASH_STATE_FILE = OUTPUT_DIR / "dashboard_state.json"
_DASH_STATE_KEYS = (
    "chartink_url_symbols",
    "chartink_link_symbols",
    "chartink_link_fetched_at",
    "chartink_links",
    "api_symbols",
    "broad_api_symbols",
    "chartink_url_fetched_at",
    "api_symbols_fetched_at",
    "broad_api_fetched_at",
    "nifty50_symbols",
)

for _k in ("chartink_link_symbols", "chartink_link_fetched_at"):
    st.session_state.setdefault(_k, {})
st.session_state.setdefault("chartink_url_symbols", [])
st.session_state.setdefault("api_symbols", [])
st.session_state.setdefault("broad_api_symbols", [])
st.session_state.setdefault("chartink_url_fetched_at", None)
st.session_state.setdefault("api_symbols_fetched_at", None)
st.session_state.setdefault("broad_api_fetched_at", None)
if "nifty50_symbols" not in st.session_state:
    st.session_state["nifty50_symbols"] = nifty50_mod.get_nifty50_symbols()
st.session_state.setdefault("chartink_links", list(S.get("chartink_links") or []))


def _today_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _mark_fetched_symbols(kind: str, symbols: list[str]) -> None:
    """Stamp fetch time so stale Chartink symbols cannot bleed into the next day."""
    now = datetime.now().isoformat(timespec="seconds")
    if kind == "chartink_url":
        st.session_state["chartink_url_symbols"] = list(symbols or [])
        st.session_state["chartink_url_fetched_at"] = now
    elif kind == "api":
        st.session_state["api_symbols"] = list(symbols or [])
        st.session_state["broad_api_symbols"] = list(symbols or [])
        st.session_state["api_symbols_fetched_at"] = now
        st.session_state["broad_api_fetched_at"] = now


def _prune_stale_daily_fetches() -> None:
    """Clear stale fetches when a new date has started so the broad API list refreshes daily."""
    today = _today_iso()
    for key, stamp_key in (
        ("chartink_url_symbols", "chartink_url_fetched_at"),
        ("api_symbols", "api_symbols_fetched_at"),
        ("broad_api_symbols", "broad_api_fetched_at"),
    ):
        stamp = st.session_state.get(stamp_key)
        if not stamp:
            continue
        try:
            fetched_day = str(stamp)[:10]
        except Exception:
            fetched_day = ""
        if fetched_day and fetched_day != today:
            st.session_state[key] = []
            st.session_state[stamp_key] = None
            st.session_state.pop("scored_by_source", None)
            st.session_state.pop("scored", None)
            st.session_state.pop("sectors", None)


def _chartink_api_union() -> list[str]:
    """Return the merged symbols from both broad-API and legacy API-clause caches."""
    seen: set[str] = set()
    out: list[str] = []
    for key in ("api_symbols", "broad_api_symbols"):
        for sym in st.session_state.get(key, []) or []:
            if sym and sym not in seen:
                seen.add(sym)
                out.append(sym)
    return out


def _store_chartink_api_symbols(symbols) -> None:
    """Keep both broad and legacy API-clause buckets in sync for compatibility."""
    merged = list(dict.fromkeys(symbols or []))
    st.session_state["api_symbols"] = merged
    st.session_state["broad_api_symbols"] = merged
    st.session_state["api_symbols_fetched_at"] = datetime.now().isoformat(timespec="seconds")
    st.session_state["broad_api_fetched_at"] = st.session_state["api_symbols_fetched_at"]


def _show_exception(context: str, exc: BaseException) -> None:
    """Log an exception to output/errors.log and surface it in the UI."""
    try:
        log_exception(context, exc)
    except Exception:
        pass
    st.error(f"{context}: {exception_summary(exc)}")
    if st.session_state.get("show_exception_details"):
        import traceback
        st.code("".join(traceback.format_exception(exc)), language="text")


def _persist_dashboard_state() -> None:
    """Save fetched-symbol state so a restart doesn't lose the day's fetches."""
    try:
        payload = {k: st.session_state.get(k) for k in _DASH_STATE_KEYS}
        json_store.write_json(_DASH_STATE_FILE, payload, indent=2, default=str)
    except Exception as exc:
        log_exception("Persist dashboard state", exc)


def _restore_dashboard_state() -> None:
    """Rehydrate symbol state saved by `_persist_dashboard_state`."""
    if st.session_state.get("_dash_state_restored"):
        return
    st.session_state["_dash_state_restored"] = True
    if not _DASH_STATE_FILE.exists():
        return
    try:
        payload = json.loads(_DASH_STATE_FILE.read_text())
    except Exception as exc:
        log_exception("Restore dashboard state", exc)
        return
    for key in _DASH_STATE_KEYS:
        value = payload.get(key)
        if value:
            st.session_state.setdefault(key, value)


# ---- per-day disk cache of Chartink link fetches ----
def _aio_symbol_cache_path(day: str | None = None) -> Path:
    day = day or datetime.now().strftime("%Y-%m-%d")
    return OUTPUT_DIR / f"symbol_cache_{day}.json"


def _aio_load_symbol_cache_today() -> dict:
    """Return {link_name: {"symbols": [...], "fetched_at": "..."}} for today."""
    path = _aio_symbol_cache_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except Exception as exc:
        log_exception("Load symbol cache", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _aio_save_symbol_cache(name: str, symbols: list[str]) -> None:
    """Persist one link's fetched symbols for the rest of the day."""
    path = _aio_symbol_cache_path()
    data = _aio_load_symbol_cache_today()
    data[name] = {
        "symbols": list(symbols),
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
    }
    try:
        json_store.write_json(path, data, indent=2)
    except Exception as exc:
        log_exception("Save symbol cache", exc)
    for old in OUTPUT_DIR.glob("symbol_cache_*.json"):
        if old != path:
            old.unlink(missing_ok=True)


def _available_symbol_sources() -> dict:
    """Map a UI label -> {"symbols": [...], "url": str|None, "name": str|None}."""
    nifty50 = st.session_state.get("nifty50_symbols") or nifty50_mod.get_nifty50_symbols()
    sources: dict[str, dict] = {
        "Nifty 50": {"symbols": list(nifty50), "url": None, "name": "Nifty 50"},
        "F&O universe": {"symbols": sorted(FNO_SYMBOLS), "url": None, "name": None},
    }
    url_syms = st.session_state.get("chartink_url_symbols") or []
    api_union = _chartink_api_union()
    if url_syms:
        sources["Chartink URL"] = {
            "symbols": list(url_syms),
            "url": S.get("scanner_url") or config.SCANNER_URL,
            "name": "Chartink URL",
        }
    if api_union:
        sources["Broad API"] = {"symbols": list(api_union), "url": None, "name": "Broad API"}

    union: set[str] = set(url_syms) | set(api_union)
    for link in st.session_state.get("chartink_links") or []:
        nm = link.get("name")
        if not nm:
            continue
        syms = (st.session_state.get("chartink_link_symbols") or {}).get(nm) or []
        sources[f"Link: {nm}"] = {
            "symbols": list(syms),
            "url": link.get("url"),
            "name": nm,
        }
        union |= set(syms)
    if union:
        sources["Everything fetched"] = {
            "symbols": sorted(union), "url": None, "name": None,
        }
    return sources


_restore_dashboard_state()
_prune_stale_daily_fetches()

with st.sidebar:
    # Load today's disk-cached fetches (see _aio_load_symbol_cache below).
    try:
        _disk_today = _aio_load_symbol_cache_today()
        for _nm, _entry in _disk_today.items():
            st.session_state["chartink_link_symbols"].setdefault(_nm, _entry["symbols"])
            st.session_state["chartink_link_fetched_at"].setdefault(_nm, _entry["fetched_at"])
    except Exception as exc:
        log_exception("Load today's symbol cache", exc)

    st.markdown("#### 📡 Data sources")
    st.session_state["show_exception_details"] = st.checkbox(
        "Show exception details",
        value=bool(st.session_state.get("show_exception_details", False)),
        help="Show full tracebacks in the app. Tracebacks are always saved to output/errors.log.",
    )

    with st.expander("🏦 Nifty 50 constituents", expanded=False):
        _n50 = st.session_state.get("nifty50_symbols") or nifty50_mod.get_nifty50_symbols()
        st.session_state["nifty50_symbols"] = list(_n50)
        st.caption(f"Current universe: **{len(_n50)}** stocks")
        if st.button("Refresh Nifty 50", key="refresh_nifty50", use_container_width=True):
            try:
                refreshed = nifty50_mod.get_nifty50_symbols(force_refresh=True)
                st.session_state["nifty50_symbols"] = list(refreshed)
                st.session_state.pop("scored_by_source", None)
                st.session_state.pop("scored", None)
                st.session_state.pop("sectors", None)
                _persist_dashboard_state()
                st.success(f"✅ Nifty 50 refreshed ({len(refreshed)} symbols)")
                st.rerun()
            except Exception as e:
                _show_exception("Refresh Nifty 50 failed", e)

    with st.expander("🌐 Chartink URL (live browser)", expanded=True):
        scanner_url = st.text_input(
            "Scanner URL",
            value=S.get("scanner_url") or config.SCANNER_URL or "",
            label_visibility="collapsed",
        )
        if st.button("Fetch from URL", type="primary", width="stretch"):
            if not scanner_url.strip():
                st.warning("Enter a Chartink scanner URL first.")
            else:
                try:
                    from chartink_extractor import fetch_symbols_from_chartink_url
                except Exception as e:
                    _show_exception("Playwright/browser setup failed", e)
                else:
                    with st.spinner("Headless Chromium → intercepting scan…"):
                        try:
                            syms = fetch_symbols_from_chartink_url(scanner_url, headless=True, timeout_ms=60000)
                            if config.EXCLUDE_NON_EQUITY:
                                syms = filter_equities(syms)
                            _mark_fetched_symbols("chartink_url", syms)
                            st.session_state.pop("scored_by_source", None)
                            st.session_state.pop("scored", None)
                            st.session_state.pop("sectors", None)
                            _persist_dashboard_state()
                            st.success(f"✅ {len(syms)} symbols fetched")
                        except Exception as e:
                            _show_exception("Live Chartink fetch failed", e)
        _u = st.session_state.get("chartink_url_symbols", [])
        if _u:
            st.caption(f"Cached: **{len(_u)}** symbols")


        with st.expander("📡 Broad API clause (Chartink)", expanded=False):
            api_clause = st.text_input(
                "Broad API scan clause",
                value=st.session_state.get("rc_api_clause") or config.SCAN_CLAUSE or "",
                label_visibility="collapsed",
                help="Select a broad universe from the Chartink API clause. This list is refreshed daily and is not reused across dates.",
            )
            if st.button("Fetch broad list API", type="primary", width="stretch", key="sidebar_fetch_broad_api"):
                if not api_clause.strip():
                    st.warning("Enter a Chartink scan clause first.")
                else:
                    try:
                        with st.spinner("Querying Chartink API…"):
                            _api_syms = fetch_chartink_symbols(api_clause)
                            if config.EXCLUDE_NON_EQUITY:
                                _api_syms = filter_equities(_api_syms)
                            _store_chartink_api_symbols(_api_syms)
                            st.session_state["rc_api_clause"] = api_clause
                            st.session_state.pop("scored_by_source", None)
                            st.session_state.pop("scored", None)
                            _persist_dashboard_state()
                            st.success(f"✅ {len(_api_syms)} symbols fetched from the broad API list")
                    except Exception as e:
                        _show_exception("Broad API fetch failed", e)
            cached_api = _chartink_api_union()
            if cached_api:
                st.caption(f"Cached: **{len(cached_api)}** symbols")
            else:
                st.caption("No cached broad API list yet.")


    st.divider()
    st.markdown("#### \U0001F39B\ufe0f Scoring & risk")
    top_n = st.number_input(
        "Top N picks", min_value=1, max_value=100,
        value=int(S.get("top_n") or config.TOP_N), step=1,
    )
    max_workers = st.number_input(
        "Max workers", min_value=1, max_value=64,
        value=int(S.get("max_workers") or config.MAX_WORKERS), step=1,
    )
    max_per_sector = st.number_input(
        "Max per sector (0 = no cap)", min_value=0, max_value=20,
        value=int(S.get("max_per_sector") or 0), step=1,
    )
    sl_mult = st.slider(
        "Stop-loss ATR x", 0.5, 5.0,
        float(S.get("stop_loss_atr_mult") or config.STOP_LOSS_ATR_MULT), 0.1,
    )
    tg_mult = st.slider(
        "Target ATR x", 0.5, 10.0,
        float(S.get("target_atr_mult") or config.TARGET_ATR_MULT), 0.1,
    )
    acct_size = st.number_input(
        "Account size (\u20b9)", min_value=1000.0,
        value=float(S.get("account_size") or config.ACCOUNT_SIZE), step=1000.0,
    )
    risk_pct = st.slider(
        "Risk per trade (%)", 0.1, 10.0,
        float(S.get("risk_per_trade_pct") or config.RISK_PER_TRADE_PCT), 0.1,
    )

    st.divider()
    st.markdown("#### \U0001F4CA Fundamentals")
    _fund_default = S.get("enable_fundamentals")
    fund_enabled = st.checkbox(
        "Enable fundamentals",
        value=bool(config.ENABLE_FUNDAMENTALS if _fund_default is None else _fund_default),
    )
    fund_weight = st.slider(
        "Fundamental weight", 0.0, 1.0,
        float(S.get("fundamental_weight") if S.get("fundamental_weight") is not None
              else config.FUNDAMENTAL_WEIGHT), 0.05,
        disabled=not fund_enabled,
    )
    _filt_default = S.get("enable_fundamental_filter")
    fund_filter = st.checkbox(
        "Filter out weak fundamentals",
        value=bool(config.ENABLE_FUNDAMENTAL_FILTER if _filt_default is None else _filt_default),
        disabled=not fund_enabled,
    )
    min_fund_score = st.slider(
        "Min fundamental score", 0, 100,
        int(S.get("min_fundamental_score") if S.get("min_fundamental_score") is not None
            else config.MIN_FUNDAMENTAL_SCORE), 1,
        disabled=not (fund_enabled and fund_filter),
    )

    st.divider()
    st.markdown("#### \U0001F916 LLM re-rank")
    llm_enabled = st.checkbox("Enable LLM", value=bool(S.get("llm_enabled", False)))
    llm_provider = st.selectbox(
        "Provider", ["openai", "ollama"],
        index=0 if str(S.get("llm_provider", "openai")) == "openai" else 1,
        disabled=not llm_enabled,
    )
    llm_model = st.text_input(
        "Model", value=str(S.get("llm_model") or "gpt-4o-mini"),
        disabled=not llm_enabled,
    )
    llm_api_key = st.text_input(
        "API key", value=str(S.get("llm_api_key") or ""), type="password",
        disabled=not llm_enabled,
    )
    llm_alpha = st.slider(
        "LLM blend weight", 0.0, 1.0, float(S.get("llm_alpha", 0.3)), 0.05,
        disabled=not llm_enabled,
    )
    llm_ollama_host = st.text_input(
        "Ollama host", value=str(S.get("llm_ollama_host") or "http://localhost:11434"),
        disabled=not llm_enabled or llm_provider != "ollama",
    )
    llm_auto = st.checkbox(
        "Auto re-rank after scan", value=bool(S.get("llm_auto", False)),
        disabled=not llm_enabled,
    )

    st.divider()
    st.markdown("#### \U0001F4BE Preferences")
    sp1, sp2 = st.columns(2)
    if sp1.button("Save settings", type="primary", width="stretch"):
        st.session_state["settings"] = {
            "scanner_url": scanner_url,
            "top_n": int(top_n),
            "max_workers": int(max_workers),
            "max_per_sector": int(max_per_sector),
            "stop_loss_atr_mult": float(sl_mult),
            "target_atr_mult": float(tg_mult),
            "account_size": float(acct_size),
            "risk_per_trade_pct": float(risk_pct),
            "enable_fundamentals": bool(fund_enabled),
            "fundamental_weight": float(fund_weight),
            "enable_fundamental_filter": bool(fund_filter),
            "min_fundamental_score": int(min_fund_score),
            "llm_enabled": bool(llm_enabled),
            "llm_provider": str(llm_provider),
            "llm_model": str(llm_model),
            "llm_api_key": str(llm_api_key),
            "llm_alpha": float(llm_alpha),
            "llm_ollama_host": str(llm_ollama_host),
            "llm_auto": bool(llm_auto),
        }
        user_settings.save(st.session_state["settings"])
        st.success("Saved \u2014 will persist across restarts.")
    if sp2.button("Reset", width="stretch"):
        user_settings.reset()
        st.session_state["settings"] = user_settings.load()
        st.rerun()

    st.divider()
    st.markdown("#### \U0001F5C4\ufe0f Data cache")
    cc1, cc2 = st.columns([2, 1])
    cc1.caption(f"TTL: {config.CACHE_TTL_MINUTES} min")
    if cc2.button("Clear", width="stretch"):
        removed = data_cache.clear()
        st.success(f"Cleared {removed} cached files")

    # ---- Sectors cache diagnostic + retry ----
    try:
        _sec_cache = sector_lookup._load_cache()
        _sec_total = len(_sec_cache)
        _sec_unknown = sum(1 for v in _sec_cache.values() if v == "Unknown")
    except Exception:
        _sec_total = _sec_unknown = 0
    sc1, sc2 = st.columns([2, 1])
    sc1.caption(f"\U0001F3F7\ufe0f Sectors: **{_sec_total}** cached "
                f"({_sec_unknown} Unknown)")
    if sc2.button("Retry", key="sec_retry", width="stretch",
                  help="Re-fetch sectors flagged as Unknown (they cache stuck "
                       "after a Yahoo hiccup and never retry otherwise)."):
        try:
            _cache = sector_lookup._load_cache()
            _to_retry = [k for k, v in _cache.items() if v == "Unknown"]
            for k in _to_retry:
                _cache.pop(k, None)
            sector_lookup._save_cache(_cache)
            if _to_retry:
                sector_lookup.get_sectors(_to_retry)
                st.session_state.pop("sectors", None)
                st.success(f"Retried {len(_to_retry)} Unknown sector(s). "
                           "Re-run analysis to pick them up.")
            else:
                st.info("No Unknown sectors to retry.")
        except Exception as _e:
            st.error(f"Sector retry failed: {_e}")

    st.caption(f"\U0001F551 History: `{config.HISTORY_PERIOD}` @ `{config.HISTORY_INTERVAL}`")
    st.caption(f"\U0001F3AF F&O universe: **{len(FNO_SYMBOLS)}** symbols")

config.STOP_LOSS_ATR_MULT = sl_mult
config.TARGET_ATR_MULT = tg_mult
config.MAX_WORKERS = int(max_workers)
config.ACCOUNT_SIZE = float(acct_size)
config.RISK_PER_TRADE_PCT = float(risk_pct)
config.ENABLE_FUNDAMENTALS = bool(fund_enabled)
config.FUNDAMENTAL_WEIGHT = float(fund_weight if fund_enabled else 0.0)
config.ENABLE_FUNDAMENTAL_FILTER = bool(fund_enabled and fund_filter)
config.MIN_FUNDAMENTAL_SCORE = int(min_fund_score)

# Expose LLM controls to helpers via session state.
st.session_state["_llm_enabled"] = bool(llm_enabled)
st.session_state["_llm_provider"] = str(llm_provider)
st.session_state["_llm_model"] = str(llm_model)
st.session_state["_llm_api_key"] = str(llm_api_key)
st.session_state["_llm_alpha"] = float(llm_alpha)
st.session_state["_llm_ollama_host"] = str(llm_ollama_host)
st.session_state["_llm_auto"] = bool(llm_auto)


# ------------------------- Helpers -------------------------
def section(title: str) -> None:
    """Render a consistent section heading in the Streamlit UI."""
    st.markdown(f"### {title}")


def _score_all(symbols: list[str], workers: int, label: str = "",
               apply_regime: bool = False,
               apply_earnings_blackout: bool = False,
               ml_bundle: dict | None = None,
               skip_fundamentals: bool = True,
               analyzer=analyze) -> list[StockScore]:
    import time as _time
    results: list[StockScore] = []

    # 1) Batch-download everything in a few network calls (fast + cache-friendly).
    # Show per-chunk progress so a big scan doesn't sit at 0% for minutes while
    # yfinance downloads 9-10 back-to-back chunks of 60 tickers each.
    pf = st.progress(0.0, text=f"[{label}] Downloading price history\u2026")

    def _pf_cb(done: int, total: int, hint: str) -> None:
        if total <= 0:
            pf.progress(1.0, text=f"[{label}] Price history cache warm")
            return
        frac = min(1.0, done / total)
        pf.progress(frac,
                    text=f"[{label}] Downloading {done}/{total} \u00b7 {hint}")

    try:
        prefetch_history(symbols, progress_cb=_pf_cb)
    except Exception as exc:
        log_exception(f"[{label}] Price history prefetch", exc)
        st.warning(
            f"[{label}] Bulk history prefetch failed ({exception_summary(exc)}). "
            "Continuing with per-symbol scoring where possible."
        )
    pf.empty()

    # 2) Score in parallel (reads from the warm cache). Fundamentals are
    # SKIPPED here by default -- they'd otherwise call yfinance/Screener for
    # every symbol, most of which get discarded before Top-N. `enrich_fundamentals`
    # is called on just the ranked picks in the Scan tab after this returns.
    progress = st.progress(0.0,
                           text=f"[{label}] Scoring 0 / {len(symbols)}")
    done = 0
    failures: list[tuple[str, str]] = []
    _t0 = _time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {
            ex.submit(analyzer, s,
                      apply_regime=apply_regime,
                      apply_earnings_blackout=apply_earnings_blackout,
                      ml_bundle=ml_bundle,
                      skip_fundamentals=skip_fundamentals): s
            for s in symbols
        }
        for fut in as_completed(futures):
            done += 1
            elapsed = _time.time() - _t0
            eta = (elapsed / done) * (len(symbols) - done) if done else 0
            progress.progress(
                done / max(1, len(symbols)),
                text=(f"[{label}] Scoring {done} / {len(symbols)}  "
                      f"\u00b7 elapsed {elapsed:0.0f}s \u00b7 "
                      f"ETA {eta:0.0f}s"),
            )
            try:
                r = fut.result()
                if r:
                    results.append(r)
            except Exception as exc:
                sym = futures[fut]
                failures.append((sym, exception_summary(exc)))
                log_exception(f"[{label}] Score {sym}", exc)
    progress.empty()
    if failures:
        preview = ", ".join(f"{sym} ({err})" for sym, err in failures[:5])
        extra = f" + {len(failures) - 5} more" if len(failures) > 5 else ""
        st.warning(f"[{label}] {len(failures)} symbols failed during scoring: {preview}{extra}")
    results.sort(key=lambda r: r.score, reverse=True)
    return results


def _apply_sector_rs_boost(scored: list[StockScore],
                            sectors_map: dict[str, str],
                            top_k: int | None = None,
                            bonus: int = 5,
                            min_members: int | None = None) -> set[str]:
    """
    Mutate `scored` in place: add `bonus` points to any StockScore whose
    sector is in the top-K by mean 63-day return.

    Also stamps `sector` on the StockScore and appends a reason line so the
    boost is visible in the UI. Returns the set of "top" sectors used.
    """
    if not scored or not sectors_map:
        return set()

    # 1) Attach sectors to each score (persists to session state / JSON).
    for s in scored:
        if not s.sector:
            s.sector = sectors_map.get(s.symbol)

    # 2) Group per-sector 63-day returns.
    per_sector_rets: dict[str, list[float]] = {}
    for s in scored:
        if s.sector and s.ret_63 is not None:
            per_sector_rets.setdefault(s.sector, []).append(float(s.ret_63))

    if not per_sector_rets:
        return set()

    sector_mean = {sec: (sum(rs) / len(rs)) for sec, rs in per_sector_rets.items()}
    member_counts = {sec: len(rs) for sec, rs in per_sector_rets.items()}

    from scoring import top_sectors_by_return
    top = top_sectors_by_return(sector_mean,
                                k=int(top_k if top_k is not None
                                      else getattr(config, "SECTOR_RS_TOP_K", 3)),
                                min_members=int(min_members if min_members is not None
                                                else getattr(config, "SECTOR_RS_MIN_MEMBERS", 2)),
                                member_counts=member_counts)
    if not top:
        return set()

    # 3) Apply the bonus once per stock. Skip if it's already there (idempotent
    # across reruns of the Scan button).
    tag = "Top-3 sector by 63d RS"
    for s in scored:
        if s.sector in top and tag not in s.reasons:
            s.score = min(100, int(s.score) + bonus)
            s.reasons.append(tag)
    return top


def _apply_sector_tailwind(scored: list[StockScore],
                           sectors_map: dict[str, str],
                           horizon: str = "month") -> int:
    """
    Nudge each stock's score by its sector's index outlook (the Sectors tab).
    Bullish sector -> +bonus, bearish -> -penalty (sector_trends.tailwind_bonus).
    Opt-in via st.session_state["use_sector_tailwind"]; uses the persisted
    sector snapshot so no extra downloads happen here. Returns count adjusted.

    A stock's GICS sector (from sector_lookup) is mapped to the nearest NSE
    sectoral index via sector_trends.SECTOR_YF_MAP. Idempotent per stock.
    """
    if not st.session_state.get("use_sector_tailwind"):
        return 0
    outs = st.session_state.get("sector_outlooks")
    if not outs:
        outs, _ = sector_trends.load_state()
    if not outs:
        return 0

    tag_prefix = "Sector tailwind"
    n = 0
    for s in scored:
        sec = getattr(s, "sector", None) or sectors_map.get(s.symbol)
        tw = sector_trends.sector_tailwind(sec, outs, horizon=horizon)
        if not tw:
            continue
        delta = sector_trends.tailwind_bonus(tw.get("score"))
        if delta == 0:
            continue
        # Idempotent: skip if we already stamped a tailwind reason.
        if any(r.startswith(tag_prefix) for r in s.reasons):
            continue
        s.score = int(max(0, min(100, int(s.score) + delta)))
        sign = "+" if delta > 0 else ""
        s.reasons.append(
            f"{tag_prefix}: {tw['index']} {tw.get('label', '')} ({sign}{delta})")
        n += 1
    return n


def _annotate_ml_probs(scored: list[StockScore], bundle: dict) -> int:
    """
    Compute ML win-probability for each already-scored stock and stamp it
    onto `s.ml_prob`. Returns the count of stocks successfully annotated.

    Uses the on-disk OHLCV cache (populated during the scan) + the same
    feature-extraction path as training, so no re-download and no re-scoring
    is needed. Failures are silent (probability stays None).
    """
    if not bundle or not scored:
        return 0
    try:
        import meta_labeler as _ml
        import scoring as _sc
        import swing_scorer as _ss
        import regime as _reg
    except Exception:
        return 0

    # Cache the market-wide context once for the whole batch.
    try:
        vix_ser = _ss.drop_forming_bar(_reg._vix_close())
        vix_val = float(vix_ser.iloc[-1]) if vix_ser is not None and len(vix_ser) else None
    except Exception:
        vix_val = None
    try:
        regime_state = _reg.current_regime().state
    except Exception:
        regime_state = "NEUTRAL"

    bench = _ss.benchmark_close()
    ok = 0
    for s in scored:
        try:
            df = _ss._download(s.symbol)
            if df is None:
                continue
            # Same intraday stabilisation as the scorer: use the completed bar.
            df = _ss.drop_forming_bar(df)
            df = _sc.compute_features(df, benchmark_close=bench)
            df = df.dropna(subset=["EMA20", "EMA50", "RSI", "ADX", "ATR", "VOL_AVG20"])
            if df.empty:
                continue
            last = df.iloc[-1]
            feats = _ml.features_from_row(last, df, len(df) - 1,
                                          vix=vix_val, regime_state=regime_state)
            if feats is None:
                continue
            p = _ml.predict_proba(bundle, feats)
            if p is not None:
                s.ml_prob = float(p)
                ok += 1
        except Exception:
            continue
    return ok


def _diversify(scored: list[StockScore], n: int, max_per_sector: int,
               sectors: dict[str, str]) -> list[StockScore]:
    """Pick up to n stocks, capping how many come from each sector."""
    if max_per_sector <= 0:
        return scored[:n]
    out: list[StockScore] = []
    counts: dict[str, int] = {}
    for s in scored:
        sec = sectors.get(s.symbol, "Unknown")
        if counts.get(sec, 0) >= max_per_sector:
            continue
        out.append(s)
        counts[sec] = counts.get(sec, 0) + 1
        if len(out) >= n:
            break
    return out


def _fund_score_value(row: StockScore):
    """
    Return the fundamental score as an int when we actually fetched it,
    else None so the Fund progress bar renders BLANK.

    A hard 50 was previously used as a placeholder, which produced a half-
    filled bar for every un-enriched row and made it look as though every
    stock had a mediocre fundamental score. In the current fast-scan flow
    (see `_score_all(skip_fundamentals=True)`) only the ranked top picks
    are enriched via `enrich_fundamentals`; everything else legitimately has
    no fundamental data yet -- surface that instead of faking it.
    """
    val = getattr(row, "fundamental_score", None)
    if val is None:
        return None
    try:
        return int(val)
    except Exception:
        return None


def _fund_reasons_value(row: StockScore) -> str:
    reasons = getattr(row, "fundamental_reasons", None)
    if reasons:
        return " · ".join(reasons)
    if getattr(row, "fundamental_score", None) is None:
        return "Not calculated for this cached row — run analysis again for live fundamentals"
    return ""


def _sector_outlooks_now():
    """Return the current sector-outlook list (session first, else disk snapshot)."""
    outs = st.session_state.get("sector_outlooks")
    if not outs:
        try:
            outs, _ = sector_trends.load_state()
            if outs:
                st.session_state["sector_outlooks"] = outs
        except Exception:
            outs = []
    return outs or []


def _sector_view_label(gics_sector: str, outs, horizon: str = "month") -> str:
    """
    Map a stock's GICS sector -> its NSE sector-index outlook label for `horizon`.
    Returns "" when unmapped or no snapshot exists.
    """
    if not gics_sector or not outs:
        return ""
    try:
        tw = sector_trends.sector_tailwind(gics_sector, outs, horizon=horizon)
    except Exception:
        return ""
    return (tw.get("label") or "") if tw else ""


def _to_df(rows: list[StockScore], sectors: dict[str, str] | None = None) -> pd.DataFrame:
    sectors = sectors or {}
    if not rows:
        return pd.DataFrame(columns=[
            "Symbol", "Sector", "Chart", "Score", "Tech", "Fund", "Price",
            "Stop Loss", "Target", "R:R", "Qty", "Confidence", "Reasons", "Fund Reasons",
        ])

    return pd.DataFrame(
        [
            {
                "Symbol": r.symbol,
                "Sector": getattr(r, "sector", None) or sectors.get(r.symbol, "Unknown"),
                "Chart": f"https://www.tradingview.com/chart/?symbol=NSE:{r.symbol}",
                "Score": r.score,
                "Tech": getattr(r, "technical_score", r.score),
                "Fund": _fund_score_value(r),
                "Price": r.price,
                "Stop Loss": r.stop_loss,
                "Target": r.target,
                "R:R": r.risk_reward,
                "Qty": getattr(r, "qty", 0),
                "Confidence": getattr(r, "confidence", ""),
                "Reasons": " · ".join(getattr(r, "reasons", []) or []),
                "Fund Reasons": _fund_reasons_value(r),
            }
            for r in rows
        ]
    )


# Pretty column config reused across all score tables.
def _score_cols() -> dict:
    return {
        "Chart": st.column_config.LinkColumn(
            "Chart", help="Open this symbol's TradingView chart in a new tab",
            display_text="📈", width="small",
        ),
        "Score": st.column_config.ProgressColumn(
            "Score", min_value=0, max_value=100, format="%d"
        ),
        "Tech": st.column_config.NumberColumn("Tech", help="Technical score before fundamental overlay", format="%d"),
        "Fund": st.column_config.ProgressColumn("Fund", help="Fundamental quality score", min_value=0, max_value=100, format="%d"),
        "Price": st.column_config.NumberColumn("Price", format="₹%.2f"),
        "Stop Loss": st.column_config.NumberColumn("Stop Loss", format="₹%.2f"),
        "Target": st.column_config.NumberColumn("Target", format="₹%.2f"),
        "R:R": st.column_config.NumberColumn("R:R", format="1:%.2f"),
        "Qty": st.column_config.NumberColumn("Qty", help="Shares to buy for fixed risk per trade", format="%d"),
    }


def _show_scores(df: pd.DataFrame, height: int | None = None) -> None:
    kwargs = dict(width="stretch", hide_index=True, column_config=_score_cols())
    if height is not None:
        kwargs["height"] = height
    st.dataframe(df, **kwargs)


def _save_json(rows: list[StockScore], name: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = OUTPUT_DIR / f"{name}_{stamp}.json"
    path.write_text(json.dumps([r.to_dict() for r in rows], indent=2))
    return path


def _run_llm_rerank(top: list[StockScore]) -> list[dict] | None:
    """Call the LLM re-rank module and return list[Ranked-as-dict] or None on error."""
    if not top:
        return None
    try:
        import llm_rerank as _lr
    except Exception as e:
        st.error(f"llm_rerank import failed: {e}")
        return None
    try:
        ranked = _lr.rerank(
            top,
            provider=st.session_state.get("_llm_provider", "gemini"),
            model=st.session_state.get("_llm_model") or None,
            alpha=float(st.session_state.get("_llm_alpha", 0.6)),
            ollama_host=st.session_state.get("_llm_ollama_host", "http://localhost:11434"),
            api_key=(st.session_state.get("_llm_api_key") or None),
        )
    except Exception as e:
        st.error(f"LLM re-rank failed: {e}")
        return None
    from dataclasses import asdict as _asdict
    return [_asdict(r) for r in ranked]


def _render_llm_ranked(rows: list[dict], save_prefix: str) -> None:
    if not rows:
        st.info("LLM returned no rows.")
        return
    df = pd.DataFrame(rows)
    df.insert(0, "Rank", range(1, len(df) + 1))
    if "symbol" in df.columns:
        df.insert(
            df.columns.get_loc("symbol") + 1, "Chart",
            "https://www.tradingview.com/chart/?symbol=NSE:" + df["symbol"].astype(str),
        )
    df = df.rename(columns={
        "symbol": "Symbol", "rule_score": "Rule", "llm_score": "LLM",
        "final_score": "Final", "verdict": "Verdict", "thesis": "Thesis",
        "risk": "Risk", "price": "Price", "stop_loss": "Stop Loss",
        "target": "Target", "risk_reward": "R:R", "confidence": "Conf", "qty": "Qty",
    })
    cfg = {
        "Chart": st.column_config.LinkColumn(
            "Chart", help="Open on TradingView", display_text="📈", width="small",
        ),
        "Final": st.column_config.ProgressColumn("Final", min_value=0, max_value=100, format="%.1f"),
        "Rule":  st.column_config.NumberColumn("Rule", format="%d"),
        "LLM":   st.column_config.NumberColumn("LLM",  format="%d"),
        "Price": st.column_config.NumberColumn("Price", format="₹%.2f"),
        "Stop Loss": st.column_config.NumberColumn("Stop Loss", format="₹%.2f"),
        "Target": st.column_config.NumberColumn("Target", format="₹%.2f"),
        "R:R":  st.column_config.NumberColumn("R:R", format="1:%.2f"),
        "Qty":  st.column_config.NumberColumn("Qty", format="%d"),
    }
    st.dataframe(df, width="stretch", hide_index=True, column_config=cfg)

    c1, c2, c3 = st.columns(3)
    c1.download_button(
        "\u2B07\ufe0f JSON", json.dumps(rows, indent=2),
        file_name=f"{save_prefix}_llm_ranked.json", mime="application/json",
        key=f"{save_prefix}_llm_json", width="stretch",
    )
    c2.download_button(
        "\u2B07\ufe0f CSV", df.to_csv(index=False),
        file_name=f"{save_prefix}_llm_ranked.csv", mime="text/csv",
        key=f"{save_prefix}_llm_csv", width="stretch",
    )
    if c3.button("\U0001F4BE Save", key=f"{save_prefix}_llm_save", width="stretch"):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = OUTPUT_DIR / f"llm_ranked_{save_prefix}_{stamp}.json"
        path.write_text(json.dumps({
            "generated_at": stamp,
            "meta": {
                "provider": st.session_state.get("_llm_provider"),
                "model": st.session_state.get("_llm_model"),
                "alpha": st.session_state.get("_llm_alpha"),
                "source": save_prefix,
            },
            "picks": rows,
        }, indent=2))
        st.success(f"Saved → {path.name}")


def _score_hist(scored: list[StockScore], key: str) -> None:
    """Small score-distribution bar chart binned 0-100 in tens."""
    if not scored:
        return
    bins = ["0-9", "10-19", "20-29", "30-39", "40-49",
            "50-59", "60-69", "70-79", "80-89", "90-100"]
    counts = [0] * 10
    for s in scored:
        idx = min(s.score // 10, 9)
        counts[idx] += 1
    chart_df = pd.DataFrame({"Score range": bins, "Stocks": counts}).set_index("Score range")
    st.bar_chart(chart_df, height=180)


def _sector_pie(picks: list[StockScore], sectors: dict[str, str], key: str) -> None:
    """Donut chart of sector allocation for the given picks."""
    if not picks:
        return
    counts: dict[str, int] = {}
    for s in picks:
        sec = sectors.get(s.symbol, "Unknown") or "Unknown"
        counts[sec] = counts.get(sec, 0) + 1
    if len(counts) <= 1:
        return
    try:
        import altair as alt
        src = pd.DataFrame({"Sector": list(counts.keys()), "Stocks": list(counts.values())})
        chart = (
            alt.Chart(src)
            .mark_arc(innerRadius=55)
            .encode(
                theta=alt.Theta("Stocks:Q", stack=True),
                color=alt.Color("Sector:N", legend=alt.Legend(title="Sector")),
                tooltip=["Sector:N", "Stocks:Q"],
            )
            .properties(height=240)
        )
        st.altair_chart(chart, width="stretch", key=f"pie_{key}")
    except Exception:
        st.bar_chart(pd.DataFrame({"Stocks": counts}))


def _render_pick_details(pick: StockScore, key_prefix: str,
                          sectors: dict[str, str] | None = None) -> None:
    """
    Detailed panel for a single selected StockScore + one-click
    "Add to Watchlist" button pre-filled from the pick.

    Rendered under the Step-3 ranked-picks tables when a row is clicked.
    """
    sectors = sectors or {}
    with st.container(border=True):
        # Header line: TradingView link + confidence pill + F&O badge.
        cA, cB = st.columns([3, 1])
        with cA:
            _tv = f"https://www.tradingview.com/chart/?symbol=NSE:{pick.symbol}"
            st.markdown(
                f"### \U0001F4CC {pick.symbol}  "
                f"[\U0001F4C8 chart]({_tv})"
            )
            _sec = sectors.get(pick.symbol) or getattr(pick, "sector", None) or "-"
            st.caption(
                f"Sector: **{_sec}** \u00b7 "
                f"Confidence: **{getattr(pick, 'confidence', '?')}** \u00b7 "
                + ("F&O \u2705" if pick.symbol in FNO_SYMBOLS else "Cash only")
            )
        with cB:
            _ml = getattr(pick, "ml_prob", None)
            if _ml is not None:
                st.metric("ML P(win)", f"{float(_ml):.2f}")

        # Core numbers row.
        m1, m2, m3, m4, m5, m6 = st.columns(6)
        m1.metric("Score", int(pick.score))
        m2.metric("Tech", int(getattr(pick, "technical_score", pick.score)))
        _fs = getattr(pick, "fundamental_score", None)
        m3.metric("Fund", "\u2013" if _fs is None else int(_fs))
        m4.metric("Price", f"\u20B9{pick.price:,.2f}")
        m5.metric("Stop",  f"\u20B9{pick.stop_loss:,.2f}")
        m6.metric("Target", f"\u20B9{pick.target:,.2f}")

        n1, n2, n3, n4 = st.columns(4)
        n1.metric("R:R", f"1:{pick.risk_reward:.2f}")
        _risk_per_share = max(0.0, float(pick.price) - float(pick.stop_loss))
        _reward_per_share = max(0.0, float(pick.target) - float(pick.price))
        n2.metric("Risk/share", f"\u20B9{_risk_per_share:,.2f}")
        n3.metric("Reward/share", f"\u20B9{_reward_per_share:,.2f}")
        n4.metric("Qty (1R)", int(getattr(pick, "qty", 0) or 0))

        # Technical reasons.
        if pick.reasons:
            st.markdown("**Why this scored:**")
            for r in pick.reasons:
                st.markdown(f"- {r}")

        # Fundamental reasons (if enriched).
        _f_reasons = getattr(pick, "fundamental_reasons", None) or []
        _mcap = getattr(pick, "market_cap_cr", None)
        _pe = getattr(pick, "trailing_pe", None)
        _roe = getattr(pick, "roe_pct", None)
        _de = getattr(pick, "debt_to_equity", None)
        if _f_reasons or _mcap or _pe or _roe or _de:
            with st.expander("\U0001F9FE Fundamentals detail", expanded=False):
                fmc = st.columns(4)
                fmc[0].metric("Market cap (\u20B9cr)",
                              f"{_mcap:,.0f}" if _mcap else "\u2013")
                fmc[1].metric("PE (TTM)", f"{_pe:.1f}" if _pe else "\u2013")
                fmc[2].metric("ROE %", f"{_roe:.1f}" if _roe else "\u2013")
                fmc[3].metric("D/E", f"{_de:.1f}" if _de else "\u2013")
                if _f_reasons:
                    for fr in _f_reasons:
                        st.markdown(f"- {fr}")

        # ---- One-click "Add to Watchlist" (prefilled) ----------------
        st.markdown("**\U0001F4CC Add to Watchlist**")
        wc1, wc2, wc3, wc4, wc5 = st.columns([1, 1, 1, 1, 1])
        _wl_type = wc1.selectbox(
            "Entry type", ["dip", "breakout"], key=f"{key_prefix}_wl_type",
            help="dip = buy when price falls to entry; breakout = buy on move up.",
        )
        _wl_entry = wc2.number_input(
            "Entry \u20B9", min_value=0.0, value=float(round(pick.price, 2)),
            step=0.5, key=f"{key_prefix}_wl_entry",
        )
        _wl_stop = wc3.number_input(
            "Stop \u20B9", min_value=0.0, value=float(round(pick.stop_loss, 2)),
            step=0.5, key=f"{key_prefix}_wl_stop",
        )
        _wl_tgt = wc4.number_input(
            "Target \u20B9", min_value=0.0, value=float(round(pick.target, 2)),
            step=0.5, key=f"{key_prefix}_wl_tgt",
        )
        _wl_tol = wc5.number_input(
            "Tol %", min_value=0.0, max_value=10.0, value=1.5, step=0.5,
            key=f"{key_prefix}_wl_tol",
        )
        _notes = st.text_input(
            "Notes (optional)",
            value=(pick.reasons[0] if pick.reasons else ""),
            key=f"{key_prefix}_wl_notes",
        )
        if st.button(
            "\U0001F4CC Add to Watchlist",
            key=f"{key_prefix}_wl_add", type="primary",
            width="stretch",
        ):
            try:
                watchlist_mod.add_item(
                    pick.symbol, float(_wl_entry),
                    entry_type=_wl_type, tol_pct=float(_wl_tol),
                    stop=float(_wl_stop) or None,
                    target=float(_wl_tgt) or None,
                    score=float(pick.score),
                    notes=_notes,
                )
                st.success(
                    f"\u2705 Added **{pick.symbol}** \u2192 Watchlist "
                    f"(entry \u20B9{_wl_entry:,.2f}, {_wl_type})."
                )
            except Exception as _e:
                st.error(f"Failed to add: {_e}")


def _render_source_block(label: str, scored: list[StockScore], n: int, save_prefix: str,
                         sectors: dict[str, str] | None = None,
                         max_per_sector: int = 0) -> None:
    sectors = sectors or {}
    with st.container(border=True):
        st.markdown(f"#### {label}")
        if not scored:
            st.info("No results for this source.")
            return

        # --- Sector-outlook filter: keep only stocks whose NSE sector index is
        # currently Bullish (from the Sectors tab snapshot). Off by default. ---
        _outs = _sector_outlooks_now()
        if _outs:
            _bull_only = st.checkbox(
                "\U0001F32C\ufe0f Only bullish-sector stocks",
                key=f"{save_prefix}_bullonly", value=False,
                help="Keep only stocks whose sector's monthly outlook is "
                     "\U0001F7E2 Bullish (per the Sectors tab). Run "
                     "\u201cAnalyze sectors\u201d there first to refresh it.",
            )
            if _bull_only:
                def _is_bull(r) -> bool:
                    sec = getattr(r, "sector", None) or sectors.get(r.symbol)
                    lbl = _sector_view_label(sec, _outs, "month")
                    return "Bullish" in lbl
                _kept = [s for s in scored if _is_bull(s)]
                st.caption(
                    f"\U0001F32C\ufe0f Bullish-sector filter: {len(_kept)} / "
                    f"{len(scored)} stocks kept.")
                scored = _kept
                if not scored:
                    st.warning("No stocks are in a currently-bullish sector. "
                               "Uncheck the filter or re-run the Sectors tab.")
                    return

        top = _diversify(scored, n, max_per_sector, sectors)
        fno_scored = [s for s in scored if s.symbol in FNO_SYMBOLS]
        fno_top = _diversify(fno_scored, n, max_per_sector, sectors)

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Scored", len(scored))
        c2.metric("Top picks", len(top))
        c3.metric("F&O picks", len(fno_top))
        c4.metric("High conf", sum(1 for s in scored if getattr(s, "confidence", "") == "High"))

        if max_per_sector > 0:
            st.caption(f"\U0001F9ED Diversified: max **{max_per_sector}** stock(s) per sector.")

        t_all, t_fno = st.tabs([f"\U0001F3C6 Top {len(top)} \u2014 All", f"\U0001F4CA Top {len(fno_top)} \u2014 F&O"])

        def _render_selectable_and_details(rows: list[StockScore], tab_key: str) -> None:
            """
            Draw a row-selectable dataframe and (if a row is picked) the
            detail + add-to-watchlist panel. Falls back gracefully on older
            Streamlit versions that don't support dataframe row selection.
            """
            df = _to_df(rows, sectors)
            selection_key = f"{save_prefix}_{tab_key}_sel"
            picked_sym = None
            try:
                event = st.dataframe(
                    df, width="stretch", hide_index=True,
                    column_config=_score_cols(),
                    key=selection_key,
                    on_select="rerun",
                    selection_mode="single-row",
                )
                sel = getattr(event, "selection", None) or {}
                rowids = sel.get("rows") or []
                if rowids:
                    idx = int(rowids[0])
                    if 0 <= idx < len(rows):
                        picked_sym = rows[idx].symbol
            except TypeError:
                # Older Streamlit -- no selection support. Fall back to a
                # dropdown so the details/add-to-watchlist flow still works.
                st.dataframe(df, width="stretch", hide_index=True,
                             column_config=_score_cols())
                _sym_opts = [""] + [r.symbol for r in rows]
                picked_sym = st.selectbox(
                    "Pick a stock for details / watchlist",
                    _sym_opts, key=f"{selection_key}_fallback",
                )

            if picked_sym:
                _pick = next((r for r in rows if r.symbol == picked_sym), None)
                if _pick is not None:
                    _render_pick_details(
                        _pick,
                        key_prefix=f"{save_prefix}_{tab_key}_{picked_sym}",
                        sectors=sectors,
                    )
            else:
                st.caption(
                    "\U0001F449 Click a row above to see the full breakdown "
                    "and add it to your Watchlist."
                )

        with t_all:
            _render_selectable_and_details(top, "all")
            if sectors:
                with st.expander("\U0001F967 Sector allocation"):
                    _sector_pie(top, sectors, key=f"{save_prefix}_all")
            a1, a2, a3 = st.columns(3)
            df_top = _to_df(top, sectors)
            a1.download_button("\u2B07\ufe0f JSON", json.dumps([s.to_dict() for s in top], indent=2),
                               file_name=f"{save_prefix}_top{n}.json", mime="application/json",
                               key=f"{save_prefix}_top_json", width="stretch")
            a2.download_button("\u2B07\ufe0f CSV", df_top.to_csv(index=False),
                               file_name=f"{save_prefix}_top{n}.csv", mime="text/csv",
                               key=f"{save_prefix}_top_csv", width="stretch")
            if a3.button("\U0001F4BE Save", key=f"{save_prefix}_save_top", width="stretch"):
                p = _save_json(top, f"{save_prefix}_top{n}")
                st.success(f"Saved \u2192 {p.name}")

        with t_fno:
            _render_selectable_and_details(fno_top, "fno")
            b1, b2, b3 = st.columns(3)
            df_fno = _to_df(fno_top, sectors)
            b1.download_button("\u2B07\ufe0f JSON", json.dumps([s.to_dict() for s in fno_top], indent=2),
                               file_name=f"{save_prefix}_fno_top{n}.json", mime="application/json",
                               key=f"{save_prefix}_fno_json", width="stretch")
            b2.download_button("\u2B07\ufe0f CSV", df_fno.to_csv(index=False),
                               file_name=f"{save_prefix}_fno_top{n}.csv", mime="text/csv",
                               key=f"{save_prefix}_fno_csv", width="stretch")
            if b3.button("\U0001F4BE Save", key=f"{save_prefix}_save_fno", width="stretch"):
                p = _save_json(fno_top, f"{save_prefix}_fno_top{n}")
                st.success(f"Saved \u2192 {p.name}")


def _render_quick_score_results(
    rows: list[StockScore],
    restored: bool = False,
    *,
    title: str = "📊 Detailed Results",
    direction: str = "bullish",
    limit: int | None = None,
) -> None:
    if not rows:
        return
    quick_scored = sorted(list(rows), key=lambda r: r.score, reverse=True)
    if limit is not None:
        quick_scored = quick_scored[:limit]
    sectors_map_qs = {
        s.symbol: getattr(s, "sector", None)
        for s in quick_scored
        if getattr(s, "sector", None)
    }
    quick_df = _to_df(quick_scored, sectors_map_qs)
    quick_df.insert(0, "Rank", range(1, len(quick_df) + 1))
    quick_df["F&O"] = ["✅" if s in FNO_SYMBOLS else "" for s in quick_df["Symbol"]]

    if restored:
        st.caption("🧠 Showing cached Quick Score results from your last run.")
    else:
        st.success(f"✅ Showing {len(quick_scored)} {direction} candidate(s)")

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Candidates", len(quick_scored))
    high_conf = sum(1 for s in quick_scored if s.score >= 80)
    med_conf = sum(1 for s in quick_scored if 60 <= s.score < 80)
    low_conf = sum(1 for s in quick_scored if s.score < 60)
    m2.metric("HIGH confidence (80+)", high_conf)
    m3.metric("MEDIUM confidence (60-79)", med_conf)
    m4.metric("LOW confidence (<60)", low_conf)

    st.subheader(title)
    _show_scores(quick_df, height=400)

    st.subheader("📥 Export")
    ex_col1, ex_col2, ex_col3 = st.columns(3)
    quick_dict = [s.to_dict() for s in quick_scored]
    key_suffix = f"qs_{direction}"

    with ex_col1:
        st.download_button(
            "📄 Download JSON",
            json.dumps(quick_dict, indent=2),
            file_name=f"quick_score_{direction}_{datetime.now().strftime('%Y%m%d_%H%M')}.json",
            mime="application/json",
            key=f"{key_suffix}_json",
        )
    with ex_col2:
        st.download_button(
            "📋 Download CSV",
            quick_df.to_csv(index=False),
            file_name=f"quick_score_{direction}_{datetime.now().strftime('%Y%m%d_%H%M')}.csv",
            mime="text/csv",
            key=f"{key_suffix}_csv",
        )
    with ex_col3:
        if direction == "bearish":
            st.caption("Bearish picks are ranked for short/avoid-list review; watchlist add is long-only.")
        elif st.button("📌 Add top 3 to Watchlist", key=f"{key_suffix}_to_wl", width="stretch"):
            for pick in quick_scored[:3]:
                try:
                    watchlist_mod.add_item(
                        pick.symbol,
                        pick.price,
                        entry_type="breakout",
                        tol_pct=1.5,
                        stop=pick.stop_loss,
                        target=pick.target,
                        notes=f"Quick score: {pick.score}/100",
                    )
                except Exception as _e:
                    st.warning(f"Could not add {pick.symbol}: {_e}")
            st.success("✅ Top 3 added to Watchlist!")

    st.subheader("📌 Stock Details")
    for i, pick in enumerate(quick_scored, 1):
        conf = "🟢 HIGH" if pick.score >= 80 else "🟡 MEDIUM" if pick.score >= 60 else "🔴 LOW"
        side_label = "Short" if direction == "bearish" else "Long"
        with st.expander(f"#{i} {pick.symbol} — Score {pick.score:.0f}/100 {conf}", expanded=i <= 3):
            detail_col1, detail_col2, detail_col3 = st.columns(3)
            with detail_col1:
                st.metric(f"{side_label} Entry", f"₹{pick.price:.2f}")
                st.metric("Stop Loss", f"₹{pick.stop_loss:.2f}")
            with detail_col2:
                st.metric("Target", f"₹{pick.target:.2f}")
                st.metric("Risk:Reward", f"1:{pick.risk_reward:.1f}")
            with detail_col3:
                st.metric("Technical Score", f"{pick.technical_score:.0f}")
                if pick.fundamental_score is not None:
                    st.metric("Fund Score", f"{pick.fundamental_score:.0f}")
            if pick.reasons:
                st.caption("**Why this scored:**")
                for reason in pick.reasons:
                    st.markdown(f"- {reason}")
            if getattr(pick, "sector", None):
                st.caption(f"**Sector:** {pick.sector}")
            if pick.fundamental_reasons:
                st.caption("**Fundamental insights:**")
                for reason in pick.fundamental_reasons:
                    st.markdown(f"- {reason}")


# ------------------------- Tabs -------------------------
_TABS = {
    "scan": "\U0001F50E  Scan",
    "pro": "\U0001F6E1\ufe0f  Pro Scan",
    "sectors": "\U0001F9ED  Sectors",
    "nse": "NSE",
    "links": "\U0001F4E1  Links",
    "all": "\U0001F680  All-in-One",
    "ml": "\U0001F916  ML Filter",
    "backtest": "\U0001F9EA  Backtest",
    "paper": "\U0001F4CA  Paper Broker",
    "results": "\U0001F4C5  Results",
    "watch": "\U0001F4CB  Watchlist",
    "quick_score": "\U0001F9F2  Quick Score",
    "stock_analyzer": "\U0001F50C  Stock Analyzer",
    "history": "\U0001F5C2  History",
    "fno": "\U0001F4C8  F&O",
}
# Only the selected section runs on each rerun (st.tabs ran all of them).
_active_label = st.radio(
    "Section", list(_TABS.values()), horizontal=True,
    key="active_tab", label_visibility="collapsed",
)
_active_key = next(k for k, v in _TABS.items() if v == _active_label)

if _active_key == "nse":
    import nse_workflow
    importlib.reload(nse_workflow)
    import nse_tab
    importlib.reload(nse_tab)
    nse_tab.render()

if _active_key == "fno":
    import fno_tab
    importlib.reload(fno_tab)
    fno_tab.render()


# ============ Scan tab ============
if _active_key == "scan":
    from ui_tabs import scan as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_annotate_ml_probs=_annotate_ml_probs, _apply_sector_rs_boost=_apply_sector_rs_boost, _apply_sector_tailwind=_apply_sector_tailwind, _chartink_api_union=_chartink_api_union, _render_llm_ranked=_render_llm_ranked, _render_source_block=_render_source_block, _run_llm_rerank=_run_llm_rerank, _score_all=_score_all, _score_hist=_score_hist, _show_scores=_show_scores, _to_df=_to_df, max_per_sector=max_per_sector, section=section, top_n=top_n)


# ============ Pro Scan tab ============
# Layered on top of the raw Scan. Applies the market-regime filter (NIFTY 200-EMA
# + India VIX) and the earnings blackout. Deliberately a separate tab so a
# RISK_OFF tape doesn't zero-out the base Scan tab -- the operator opts in here.
if _active_key == "pro":
    from ui_tabs import pro as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_apply_sector_rs_boost=_apply_sector_rs_boost, _apply_sector_tailwind=_apply_sector_tailwind, _chartink_api_union=_chartink_api_union, _persist_dashboard_state=_persist_dashboard_state, _render_source_block=_render_source_block, _score_all=_score_all, max_per_sector=max_per_sector, section=section, top_n=top_n)


# ============ Sectors tab ============
# Sector-rotation outlook. Works off NSE sectoral *indices* (NIFTY BANK, IT, ...)
# instead of aggregating per-stock sectors -> clean data, no rate limits.
# For each sector it blends trend structure + momentum + relative-strength vs
# NIFTY into a 0-100 "bull score" and a Bullish/Neutral/Bearish label for two
# horizons: next week (~5 trading days) and next month (~21 trading days).
if _active_key == "sectors":
    from ui_tabs import sectors as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_available_symbol_sources=_available_symbol_sources, _score_all=_score_all, _score_cols=_score_cols, _to_df=_to_df, max_workers=max_workers)


# ============ Links tab ============
# Manage MULTIPLE saved Chartink scanners. Each fetched link becomes its own
# source (key "link:<name>") that flows into the Scan / Pro Scan / ML tabs
# exactly like the sidebar URL + API-clause sources.
if _active_key == "links":
    from ui_tabs import links as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_aio_save_symbol_cache=_aio_save_symbol_cache, section=section)


# ============ All-in-One tab ============
# One-page workflow: for each saved Chartink link (and the sidebar sources),
# perform Step 1 (fetch) -> Step 2 (score) -> Step 3 (rank) -> Step 3b (ML
# meta-filter) and render one column per source SIDE BY SIDE so the user sees
# every scanner's top picks + ML-approved picks on a single screen.
if _active_key == "all":
    from ui_tabs import all as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_aio_load_symbol_cache_today=_aio_load_symbol_cache_today, _aio_save_symbol_cache=_aio_save_symbol_cache, _annotate_ml_probs=_annotate_ml_probs, _apply_sector_rs_boost=_apply_sector_rs_boost, _apply_sector_tailwind=_apply_sector_tailwind, _chartink_api_union=_chartink_api_union, _score_all=_score_all, _score_cols=_score_cols, _to_df=_to_df, section=section, top_n=top_n)


# ============ ML Filter tab ============
# Lopez-de-Prado meta-labeling: train a binary classifier on historical
# rule-approved signals. The primary model (rule scorer) decides direction /
# entry; the secondary model decides *whether to actually take* the trade.
if _active_key == "ml":
    from ui_tabs import ml as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_chartink_api_union=_chartink_api_union, _store_chartink_api_symbols=_store_chartink_api_symbols, section=section)


# ============ Backtest tab ============
if _active_key == "backtest":
    from ui_tabs import backtest as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(section=section, sl_mult=sl_mult, tg_mult=tg_mult)


# ============ Paper Broker tab ============
# Live paper-trading harness. Consumes today's scan/LLM picks, marks
# positions to market using yfinance quotes, and produces a real equity
# curve. Same exit logic as backtest.py so paper R is directly comparable.
if _active_key == "paper":
    from ui_tabs import paper as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_annotate_ml_probs=_annotate_ml_probs, section=section, top_n=top_n)


def _rc_html_table(df: pd.DataFrame, fmt: dict | None = None,
                   colour: dict | None = None, links: dict | None = None) -> str:
    """Static HTML table for the Results tab.

    st.dataframe's grid captures the mouse wheel, so the page could not scroll
    while the pointer was over a table (and never if the table was expanded).
    A plain HTML table has no inner scroll box, so the page always scrolls.
    Trade-off: no click-to-sort and no column tooltips.

    fmt:    column -> format string, e.g. "{:,.2f}"
    colour: column -> function(raw_value) -> CSS string
    links:  column -> link text (cell value is the URL), or column -> function(value)
            returning a URL (cell text is the value itself)
    """
    import numbers
    from html import escape as _esc

    fmt = fmt or {}
    colour = colour or {}
    links = links or {}
    _TD = ("padding:4px 8px;border-bottom:1px solid rgba(128,128,128,0.25);"
           "white-space:nowrap;text-align:left;")
    _TH = ("padding:6px 8px;text-align:left;background:rgba(128,128,128,0.15);"
           "border-bottom:2px solid rgba(128,128,128,0.4);white-space:nowrap;")

    def _missing(v) -> bool:
        if v is None:
            return True
        try:
            return bool(pd.isna(v))
        except (TypeError, ValueError):
            return False

    def _cell(col, v) -> str:
        if _missing(v):
            return "\u2013"
        if col in links and callable(links[col]):
            return (f'<a href="{_esc(links[col](v), quote=True)}" target="_blank" '
                    f'rel="noopener">{_esc(str(v))}</a>')
        if col in links:
            return (f'<a href="{_esc(str(v), quote=True)}" target="_blank" '
                    f'rel="noopener">{_esc(links[col])}</a>')
        if isinstance(v, numbers.Real) and not isinstance(v, bool):
            if col in fmt:
                try:
                    return _esc(fmt[col].format(v))
                except (ValueError, TypeError):
                    pass
            if float(v).is_integer():
                return _esc(str(int(v)))
        return _esc(str(v))

    head = "".join(f'<th style="{_TH}">{_esc(str(c))}</th>' for c in df.columns)
    body = []
    for _, row in df.iterrows():
        tds = []
        for c in df.columns:
            v = row[c]
            css = ""
            if c in colour:
                try:
                    css = colour[c](v) or ""
                except Exception:
                    css = ""
            tds.append(f'<td style="{_TD}{css}">{_cell(c, v)}</td>')
        body.append("<tr>" + "".join(tds) + "</tr>")
    return (
        '<div style="overflow-x:auto;width:100%;">'
        '<table style="border-collapse:collapse;font-size:13px;">'
        f"<thead><tr>{head}</tr></thead>"
        f"<tbody>{''.join(body)}</tbody>"
        "</table></div>"
    )


# ============ Results tab ============
if _active_key == "results":
    from ui_tabs import results as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_chartink_api_union=_chartink_api_union, _rc_html_table=_rc_html_table, _store_chartink_api_symbols=_store_chartink_api_symbols, section=section)


# ============ Watchlist tab ============
if _active_key == "watch":
    from ui_tabs import watch as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(section=section)


# ============ Quick Score tab ============
if _active_key == "quick_score":
    from ui_tabs import quick_score as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(_persist_dashboard_state=_persist_dashboard_state, _render_quick_score_results=_render_quick_score_results, _score_all=_score_all, _show_exception=_show_exception, section=section)


# ============ Stock Analyzer tab ============
# Professional individual stock analyzer with detailed technical and fundamental analysis.
if _active_key == "stock_analyzer":
    from ui_tabs import stock_analyzer as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render()


# ============ History tab ============
if _active_key == "history":
    from ui_tabs import history as _tab_mod
    importlib.reload(_tab_mod)
    _tab_mod.render(OUTPUT_DIR=OUTPUT_DIR, _score_cols=_score_cols, section=section)
