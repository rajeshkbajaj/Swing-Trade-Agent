"""Links section of the dashboard (extracted from app.py)."""
from __future__ import annotations

import config
import streamlit as st
import user_settings
from fno_list import FNO_SYMBOLS
from instrument_filter import filter_equities

def render(*, _aio_save_symbol_cache, section) -> None:
    section("\U0001F4E1  Chartink links  \u00b7  multi-scanner manager")
    st.caption(
        "Save several Chartink scanner URLs, fetch each with one click, and "
        "they automatically appear as sources in the Scan and Pro Scan tabs."
    )

    def _persist_links() -> None:
        """Write the current link list (name+url only) to user settings."""
        try:
            st.session_state["settings"]["chartink_links"] = [
                {"name": l["name"], "url": l["url"]}
                for l in st.session_state.get("chartink_links", [])
            ]
            user_settings.save(st.session_state["settings"])
        except Exception:
            pass

    # ---- Add a new link ----
    with st.container(border=True):
        st.markdown("##### \u2795 Add a scanner")
        ac1, ac2, ac3 = st.columns([2, 4, 1])
        new_name = ac1.text_input("Name", key="new_link_name",
                                   placeholder="e.g. VCP breakout")
        new_url = ac2.text_input("Chartink URL", key="new_link_url",
                                 placeholder="https://chartink.com/screener/...")
        ac3.write("")
        ac3.write("")
        if ac3.button("Add", use_container_width=True, key="add_link_btn"):
            nm = (new_name or "").strip()
            url = (new_url or "").strip()
            if not nm or not url:
                st.warning("Enter both a name and a URL.")
            elif any(l["name"] == nm for l in st.session_state["chartink_links"]):
                st.warning(f"A link named '{nm}' already exists.")
            else:
                st.session_state["chartink_links"].append({"name": nm, "url": url})
                _persist_links()
                st.rerun()

    links = st.session_state.get("chartink_links", [])

    # ---- Bulk actions ----
    if links:
        bc1, bc2, bc3 = st.columns([1, 1.4, 1])
        fetch_all = bc1.button("\U0001F504 Fetch all", type="primary",
                                use_container_width=True, key="fetch_all_links")
        fetch_all_pro = bc2.button("\U0001F6E1\ufe0f Fetch all + run Pro Scan",
                                    use_container_width=True, key="fetch_all_pro",
                                    help="Fetch every saved link, then run Pro Scan "
                                         "(regime + earnings filters) on them.")
        if bc3.button("\U0001F5D1\ufe0f Clear symbols", use_container_width=True,
                      key="clear_link_syms"):
            st.session_state["chartink_link_symbols"] = {}
            st.rerun()
    else:
        fetch_all = False
        fetch_all_pro = False
        st.info("No saved links yet. Add one above (or use the sidebar for the "
                "primary URL / API clause).")

    def _fetch_link(url: str) -> list[str]:
        from chartink_extractor import fetch_symbols_from_chartink_url
        syms = fetch_symbols_from_chartink_url(url, headless=True, timeout_ms=60000)
        if config.EXCLUDE_NON_EQUITY:
            syms = filter_equities(syms)
        return syms

    # Pre-flight Playwright check ONCE per render so the per-link loop below
    # doesn't spam a separate error toast for every saved link.
    _pw_error: str | None = None
    if fetch_all or fetch_all_pro:
        try:
            from chartink_extractor import fetch_symbols_from_chartink_url as _pw_check  # noqa
        except Exception as _e:
            _pw_error = str(_e)
            st.error(f"Playwright not available: {_pw_error}. "
                     "Install with `pip install playwright && playwright install chromium`.")
            fetch_all = False
            fetch_all_pro = False

    # ---- Per-link rows ----
    for idx, link in enumerate(list(links)):
        nm = link["name"]
        url = link["url"]
        cached = st.session_state.get("chartink_link_symbols", {}).get(nm, [])
        with st.container(border=True):
            lc1, lc2, lc3, lc4, lc5 = st.columns([3, 1, 1.3, 1, 1])
            with lc1:
                st.markdown(f"**\U0001F4E1 {nm}**")
                st.caption(url)
                if cached:
                    in_fno = len([s for s in cached if s in FNO_SYMBOLS])
                    st.caption(f"Cached: **{len(cached)}** symbols  \u00b7  F&O: {in_fno}")
                _ts = st.session_state.get("chartink_link_fetched_at", {}).get(nm)
                if _ts:
                    st.caption(f"\U0001F552 Last fetched: {_ts}")
            do_fetch = lc2.button("Fetch", key=f"fetch_link_{idx}",
                                   use_container_width=True)
            do_fetch_pro = lc3.button("\U0001F6E1\ufe0f Fetch + Pro",
                                       key=f"fetch_pro_link_{idx}",
                                       use_container_width=True,
                                       help="Fetch this link and immediately run "
                                            "Pro Scan on just these symbols.")
            open_link = lc4.link_button("Open", url, use_container_width=True)
            remove = lc5.button("Remove", key=f"rm_link_{idx}",
                                 use_container_width=True)

            if remove:
                st.session_state["chartink_links"] = [
                    l for l in st.session_state["chartink_links"] if l["name"] != nm
                ]
                st.session_state.get("chartink_link_symbols", {}).pop(nm, None)
                _persist_links()
                st.rerun()

            if do_fetch or do_fetch_pro or fetch_all or fetch_all_pro:
                try:
                    from chartink_extractor import fetch_symbols_from_chartink_url  # noqa
                except Exception as e:
                    st.error(f"Playwright not available: {e}")
                else:
                    with st.spinner(f"[{nm}] headless Chromium \u2192 intercepting scan\u2026"):
                        try:
                            syms = _fetch_link(url)
                            st.session_state.setdefault("chartink_link_symbols", {})[nm] = syms
                            from datetime import datetime as _dt
                            st.session_state.setdefault("chartink_link_fetched_at", {})[nm] = (
                                _dt.now().strftime("%Y-%m-%d %H:%M")
                            )
                            _aio_save_symbol_cache(nm, syms)  # persist for the day
                            # New symbols invalidate any prior scored results.
                            st.session_state.pop("scored_by_source", None)
                            st.success(f"\u2705 [{nm}] {len(syms)} symbols fetched")
                        except Exception as e:
                            st.error(f"[{nm}] fetch failed: {e}")

            # Per-link "Fetch + Pro": scope the auto Pro Scan to just this source.
            if do_fetch_pro:
                st.session_state["_auto_run_pro"] = True
                st.session_state["_auto_run_pro_only"] = f"link:{nm}"
                st.rerun()

    # After a "Fetch all + run Pro Scan", set the trigger and rerun so the
    # Pro Scan tab (which renders above this one) picks it up on the next pass.
    if fetch_all_pro:
        st.session_state["_auto_run_pro"] = True
        st.rerun()

    if links and any(st.session_state.get("chartink_link_symbols", {}).values()):
        st.caption("\u2705 Fetched links now appear as sources in the **Scan** and "
                   "**Pro Scan** tabs, and in the **ML Filter** universe pickers.")
