"""Fetch the symbol shortlist from a Chartink scanner."""
from __future__ import annotations

import re
import requests


CHARTINK_BASE = "https://chartink.com"
SCREENER_URL = f"{CHARTINK_BASE}/screener/"
PROCESS_URL = f"{CHARTINK_BASE}/screener/process"

_CSRF_RE = re.compile(r'name="csrf-token"\s+content="([^"]+)"')

# Scan clause is embedded on every public scanner page. Try a few common patterns.
_SCAN_CLAUSE_PATTERNS = [
    re.compile(r'"scan_clause"\s*:\s*"((?:[^"\\]|\\.)*)"'),
    re.compile(r"\$\(['\"]#scan-clause['\"]\)\.val\(['\"]((?:[^'\"\\]|\\.)*)['\"]\)"),
    re.compile(r"\$\(['\"]#backtest-input['\"]\)\.val\(['\"]((?:[^'\"\\]|\\.)*)['\"]\)"),
]


def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (compatible; swing-trade-agent/1.0)",
    })
    return s


def _csrf_token(session: requests.Session, page_url: str = SCREENER_URL, timeout: int = 20) -> str:
    page = session.get(page_url, timeout=timeout)
    page.raise_for_status()
    match = _CSRF_RE.search(page.text)
    if not match:
        raise RuntimeError(f"Unable to locate CSRF token on {page_url}")
    return match.group(1)


def _normalize_scanner_url(scanner: str) -> str:
    """Accept either a full URL or a slug (e.g. 'daily-volume-gainers-5')."""
    if scanner.startswith("http://") or scanner.startswith("https://"):
        return scanner.rstrip("/")
    slug = scanner.strip("/").removeprefix("screener/")
    return f"{CHARTINK_BASE}/screener/{slug}"


def fetch_scan_clause_from_url(scanner: str, timeout: int = 20) -> str:
    """Extract the `scan_clause` string from a public Chartink scanner page."""
    url = _normalize_scanner_url(scanner)
    with _new_session() as s:
        resp = s.get(url, timeout=timeout)
        resp.raise_for_status()
        html = resp.text
        for pattern in _SCAN_CLAUSE_PATTERNS:
            m = pattern.search(html)
            if m:
                return m.group(1).encode("utf-8").decode("unicode_escape")
    raise RuntimeError(
        f"Could not auto-extract scan_clause from {url}. "
        "Open the scanner in a browser, copy the clause manually, "
        "and set SCAN_CLAUSE in config.py."
    )


def fetch_chartink_symbols(scan_clause: str, timeout: int = 20) -> list[str]:
    """Run a Chartink scan and return the NSE symbols."""
    with _new_session() as session:
        token = _csrf_token(session, SCREENER_URL, timeout)
        resp = session.post(
            PROCESS_URL,
            headers={
                "x-csrf-token": token,
                "x-requested-with": "XMLHttpRequest",
                "Referer": SCREENER_URL,
            },
            data={"scan_clause": scan_clause},
            timeout=timeout,
        )
        resp.raise_for_status()
        rows = resp.json().get("data", []) or []
        return [row["nsecode"] for row in rows if row.get("nsecode")]


def fetch_symbols_from_scanner_url(scanner: str, timeout: int = 20) -> tuple[list[str], str]:
    """Pull clause from a public scanner URL/slug, then run it.

    Returns (symbols, resolved_scan_clause).
    """
    clause = fetch_scan_clause_from_url(scanner, timeout)
    symbols = fetch_chartink_symbols(clause, timeout)
    return symbols, clause
