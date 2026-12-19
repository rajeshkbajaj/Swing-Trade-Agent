"""
Fetch the **stock list** from any Chartink scanner URL by driving a headless
browser (Playwright), letting the SPA make its own XHR calls, and intercepting
the `/screener/process` response.

Works for the new visual-builder scanners (like /daily-volume-gainers-5)
that no longer expose a `scan_clause` string anywhere on the page.

Public API:
    fetch_symbols_from_chartink_url(url, headless=True, timeout_ms=60000)
        -> list[str]   # NSE symbols
"""
from __future__ import annotations

import json
import threading


def fetch_symbols_from_chartink_url(
    url: str,
    *,
    headless: bool = True,
    timeout_ms: int = 60000,
    verify_ssl: bool = False,
) -> list[str]:
    """Open a Chartink scanner URL, run the scan, return the NSE symbols."""
    from playwright.sync_api import sync_playwright

    captured: dict = {"data": None, "error": None}
    result_event = threading.Event()

    def _on_response(resp):
        if "screener/process" not in resp.url:
            return
        try:
            text = resp.text()
        except Exception as e:
            captured["error"] = f"Could not read response body: {e}"
            result_event.set()
            return
        try:
            payload = json.loads(text)
        except Exception:
            return
        data = payload.get("data")
        if isinstance(data, list):
            captured["data"] = data
            result_event.set()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                *(["--ignore-certificate-errors"] if not verify_ssl else []),
            ],
        )
        try:
            ctx = browser.new_context(
                ignore_https_errors=not verify_ssl,
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
            )
            page = ctx.new_page()
            page.set_default_timeout(timeout_ms)
            page.on("response", _on_response)

            page.goto(url, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=timeout_ms)
            except Exception:
                pass

            for sel in (
                "button:has-text('Run Scan')",
                "button:has-text('Run')",
                "button:has-text('Scan')",
                "button:has-text('Search')",
                "button:has-text('Refresh')",
            ):
                try:
                    btn = page.locator(sel).first
                    if btn.count() and btn.is_visible():
                        btn.click(timeout=4000)
                        break
                except Exception:
                    continue

            result_event.wait(timeout=timeout_ms / 1000)
            page.wait_for_timeout(1500)
        finally:
            browser.close()

    if captured["error"]:
        raise RuntimeError(str(captured["error"]))
    data = captured["data"]
    if data is None:
        raise RuntimeError(
            "No /screener/process response was captured. The page may have "
            "failed to load, the scanner may be empty, or Chartink may have "
            "changed its API."
        )
    symbols: list[str] = []
    seen: set[str] = set()
    for row in data:
        sym = (row.get("nsecode") or row.get("symbol") or "").strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            symbols.append(sym)
    return symbols


if __name__ == "__main__":
    import sys
    target = sys.argv[1] if len(sys.argv) > 1 else "https://chartink.com/screener/vcp-breakout-pattern"
    syms = fetch_symbols_from_chartink_url(target, headless=True)
    print(f"{len(syms)} symbols:")
    print(", ".join(syms[:30]) + ("..." if len(syms) > 30 else ""))
