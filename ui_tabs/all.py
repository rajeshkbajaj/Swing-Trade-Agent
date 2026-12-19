"""All-in-One section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import config
import sector_lookup
import streamlit as st
from fno_list import FNO_SYMBOLS
from instrument_filter import filter_equities
from swing_scorer import StockScore
from swing_scorer import enrich_fundamentals

def render(*, _aio_load_symbol_cache_today, _aio_save_symbol_cache, _annotate_ml_probs, _apply_sector_rs_boost, _apply_sector_tailwind, _chartink_api_union, _score_all, _score_cols, _to_df, section, top_n) -> None:
    section("\U0001F680  All-in-One \u00b7 fetch + score + rank + ML per link")
    st.caption(
        "Runs every saved link end-to-end and renders each source as its own "
        "column: fetched symbols \u2192 rules top-N \u2192 ML-approved top-N. "
        "One click, everything visible at once."
    )

    _all_sources: dict[str, list[str]] = {}
    _all_titles: dict[str, str] = {}
    if st.session_state.get("chartink_url_symbols"):
        _all_sources["chartink_url"] = st.session_state["chartink_url_symbols"]
        _all_titles["chartink_url"] = "\U0001F310 Chartink URL (sidebar)"
    api_union = _chartink_api_union()
    if api_union:
        _all_sources["api_clause"] = api_union
        _all_titles["api_clause"] = "\U0001F4E1 Broad API (sidebar)"
    for _ln in st.session_state.get("chartink_links", []):
        _nm = _ln.get("name")
        if not _nm:
            continue
        _key = f"link:{_nm}"
        _all_sources[_key] = st.session_state.get("chartink_link_symbols", {}).get(_nm, [])
        _all_titles[_key] = f"\U0001F4E1 {_nm}"

    if not _all_sources:
        st.info("No sources yet. Add scanners in the **Links** tab (or fetch "
                "the sidebar URL) first.")
    else:
        oc1, oc2, oc3, oc4 = st.columns([1.4, 1, 1, 1])
        do_fetch_all_aio = oc1.button(
            "\U0001F504 Fetch missing + score all", type="primary",
            use_container_width=True, key="aio_run",
            help="For each link with no cached symbols, fetch it. Then score "
                 "every source and annotate with ML."
        )
        force_refetch = oc2.toggle("Force re-fetch", value=False, key="aio_force",
                                    help="Re-fetch every link even if today's "
                                         "cached symbols are on disk.")
        force_rescore = oc3.toggle("Force re-score", value=False, key="aio_rescore",
                                    help="Discard cached scores and re-run analyze().")
        aio_top_n = oc4.number_input("Top N", 3, 50, int(top_n), step=1, key="aio_top_n")

        try:
            import meta_labeler as _ml_aio
            _aio_bundle = _ml_aio.load_model()
        except Exception:
            _aio_bundle = None
        _aio_thr = float(_aio_bundle.get("threshold", 0.55)) if _aio_bundle else 0.55
        if _aio_bundle is None:
            st.caption("\U0001F916 No ML model trained yet \u2014 the Rules + ML "
                       "column will be hidden. Train one in **ML Filter**.")

        if do_fetch_all_aio:
            try:
                from chartink_extractor import fetch_symbols_from_chartink_url
                _fetch_ok = True
            except Exception as _e:
                _fetch_ok = False
                st.error(f"Playwright not available for fetch: {_e}")

            if _fetch_ok:
                from datetime import datetime as _dt
                # Pull today's disk-cached fetches once so we skip network
                # calls for any link already fetched earlier today (even in a
                # previous app session).
                _disk_cache_today = _aio_load_symbol_cache_today()
                for _ln in st.session_state.get("chartink_links", []):
                    _nm = _ln.get("name"); _url = _ln.get("url")
                    if not _nm or not _url:
                        continue
                    _key = f"link:{_nm}"
                    _cached = st.session_state.get("chartink_link_symbols", {}).get(_nm, [])
                    if not _cached and _nm in _disk_cache_today and not force_refetch:
                        # Restore from disk into session state.
                        _cached = _disk_cache_today[_nm]["symbols"]
                        st.session_state.setdefault(
                            "chartink_link_symbols", {})[_nm] = _cached
                        st.session_state.setdefault(
                            "chartink_link_fetched_at", {})[_nm] = (
                            _disk_cache_today[_nm]["fetched_at"]
                        )
                        _all_sources[_key] = _cached
                        st.caption(f"\U0001F4BE [{_nm}] restored {len(_cached)} "
                                   f"symbols from today's cache (no re-fetch).")
                    if _cached and not force_refetch:
                        continue
                    with st.spinner(f"[{_nm}] fetching\u2026"):
                        try:
                            _syms = fetch_symbols_from_chartink_url(
                                _url, headless=True, timeout_ms=60000
                            )
                            if config.EXCLUDE_NON_EQUITY:
                                _syms = filter_equities(_syms)
                            st.session_state.setdefault(
                                "chartink_link_symbols", {})[_nm] = _syms
                            st.session_state.setdefault(
                                "chartink_link_fetched_at", {})[_nm] = (
                                _dt.now().strftime("%Y-%m-%d %H:%M")
                            )
                            _aio_save_symbol_cache(_nm, _syms)  # persist for the day
                            _all_sources[_key] = _syms
                        except Exception as _e:
                            st.error(f"[{_nm}] fetch failed: {_e}")

            _cached_scored = st.session_state.get("aio_scored_by_source", {})
            _new_scored: dict[str, list[StockScore]] = {}
            for _key, _syms in _all_sources.items():
                if not _syms:
                    _new_scored[_key] = []
                    continue
                if not force_rescore and _key in _cached_scored and _cached_scored[_key]:
                    _new_scored[_key] = _cached_scored[_key]
                    continue
                with st.spinner(f"[{_all_titles[_key]}] scoring {len(_syms)}\u2026"):
                    _new_scored[_key] = _score_all(_syms, config.MAX_WORKERS, _key)

            # De-duplicate ACROSS sources by keeping one canonical StockScore
            # per symbol and pointing every per-source list at that same
            # object. Without this, sector-RS boost and ML annotation would
            # only reach the first source that contains a given symbol --
            # duplicate copies in other sources would render without a
            # sector-boost and without an ml_prob (silent ML veto).
            _canonical: dict[str, StockScore] = {}
            for _key in _new_scored:
                _rebuilt: list[StockScore] = []
                for _s in _new_scored[_key]:
                    _c = _canonical.setdefault(_s.symbol, _s)
                    _rebuilt.append(_c)
                _new_scored[_key] = _rebuilt
            _merged_all: list[StockScore] = list(_canonical.values())

            try:
                _sectors_map = sector_lookup.get_sectors(
                    [s.symbol for s in _merged_all]
                )
            except Exception:
                _sectors_map = {}
            try:
                _apply_sector_rs_boost(_merged_all, _sectors_map)
                _apply_sector_tailwind(_merged_all, _sectors_map)
                for _key in _new_scored:
                    _new_scored[_key].sort(key=lambda r: r.score, reverse=True)
            except Exception:
                pass

            if _aio_bundle is not None:
                if _merged_all:
                    with st.spinner("ML meta-labeler: scoring picks\u2026"):
                        try:
                            _annotate_ml_probs(_merged_all, _aio_bundle)
                        except Exception as _e:
                            st.warning(f"ML annotation failed: {_e}")

            # Enrich fundamentals for the union of ranked picks only.
            try:
                _n_top = int(aio_top_n)
                _fx_pool: list[StockScore] = []
                _fx_seen: set[str] = set()
                for _src_list in _new_scored.values():
                    for _s in _src_list[: max(_n_top * 2, 20)]:
                        if _s.symbol not in _fx_seen:
                            _fx_seen.add(_s.symbol)
                            _fx_pool.append(_s)
                if _fx_pool:
                    with st.spinner(
                        f"Enriching fundamentals for {len(_fx_pool)} ranked picks\u2026"
                    ):
                        enrich_fundamentals(_fx_pool)
                    for _key in _new_scored:
                        _new_scored[_key].sort(key=lambda r: r.score, reverse=True)
            except Exception:
                pass

            st.session_state["aio_scored_by_source"] = _new_scored
            st.session_state["aio_sectors"] = _sectors_map
            st.success(
                f"\u2705 Done \u2014 "
                f"{sum(len(v) for v in _new_scored.values())} scored across "
                f"{len(_new_scored)} source(s)."
            )

        st.write("")
        _scored_by_src = st.session_state.get("aio_scored_by_source", {})
        _sectors_map = st.session_state.get("aio_sectors", {})

        if not _scored_by_src:
            st.caption("Click **Fetch missing + score all** to populate the grid.")
        else:
            _n = int(aio_top_n)
            _keys = list(_all_sources.keys())
            CHUNK = 3  # rows of at most 3 columns so tables stay readable
            for _start in range(0, len(_keys), CHUNK):
                _row_keys = _keys[_start:_start + CHUNK]
                _cols = st.columns(len(_row_keys))
                for _col, _key in zip(_cols, _row_keys):
                    _syms = _all_sources.get(_key, [])
                    _scored = _scored_by_src.get(_key, [])
                    with _col:
                        with st.container(border=True):
                            st.markdown(f"#### {_all_titles.get(_key, _key)}")
                            _in_fno = len([s for s in _syms if s in FNO_SYMBOLS])
                            m1, m2, m3 = st.columns(3)
                            m1.metric("Fetched", len(_syms))
                            m2.metric("F&O", _in_fno)
                            m3.metric("Scored", len(_scored))

                            if not _scored:
                                st.info("No scored picks yet.")
                                continue

                            _rules_top = sorted(_scored,
                                                key=lambda r: r.score,
                                                reverse=True)[:_n]

                            st.markdown("**\U0001F4CB Rules top**")
                            st.dataframe(
                                _to_df(_rules_top, _sectors_map),
                                width="stretch", hide_index=True, height=260,
                                column_config=_score_cols(),
                            )

                            if _aio_bundle is not None:
                                _ml_ok = [s for s in _scored
                                          if getattr(s, "ml_prob", None) is not None
                                          and s.ml_prob >= _aio_thr]
                                _ml_top = sorted(_ml_ok,
                                                 key=lambda r: r.score,
                                                 reverse=True)[:_n]
                                _kept_syms = {s.symbol for s in _ml_top}
                                _vetoed = sum(1 for s in _rules_top
                                              if s.symbol not in _kept_syms)
                                st.markdown(
                                    f"**\U0001F916 Rules + ML** "
                                    f"(P \u2265 {_aio_thr}) \u00b7 "
                                    f"kept {len(_ml_top)} \u00b7 "
                                    f"vetoed {_vetoed}"
                                )
                                if _ml_top:
                                    st.dataframe(
                                        _to_df(_ml_top, _sectors_map),
                                        width="stretch", hide_index=True,
                                        height=260,
                                        column_config=_score_cols(),
                                    )
                                else:
                                    st.warning("All picks vetoed by ML.")
