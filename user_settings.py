"""
Persist user-tunable settings to a JSON file so they survive app restarts.

Only UI-tunable knobs are stored here (capital, risk, ATR multiples, Top-N,
workers, scanner URL, etc.). Static structural config stays in config.py.
"""
from __future__ import annotations

import json
from pathlib import Path

import json_store

_SETTINGS_FILE = Path(__file__).parent / "user_settings.json"

DEFAULTS: dict = {
    "scanner_url": None,            # falls back to config.SCANNER_URL
    "top_n": 20,
    "max_workers": None,           # falls back to config.MAX_WORKERS
    "max_per_sector": 0,
    "stop_loss_atr_mult": None,    # falls back to config.STOP_LOSS_ATR_MULT
    "target_atr_mult": None,       # falls back to config.TARGET_ATR_MULT
    "account_size": None,          # falls back to config.ACCOUNT_SIZE
    "risk_per_trade_pct": None,    # falls back to config.RISK_PER_TRADE_PCT
    "enable_fundamentals": None,   # falls back to config.ENABLE_FUNDAMENTALS
    "fundamental_weight": None,    # falls back to config.FUNDAMENTAL_WEIGHT
    "enable_fundamental_filter": None,
    "min_fundamental_score": None,
    # Extra saved Chartink scanners: [{"name": str, "url": str}, ...].

    # Managed from the "Links" tab; symbols themselves are fetched at runtime
    # (not persisted, since they go stale).
    "chartink_links": [],
}


def load() -> dict:
    """Return saved settings merged over DEFAULTS."""
    data = dict(DEFAULTS)
    if _SETTINGS_FILE.exists():
        try:
            data.update(json.loads(_SETTINGS_FILE.read_text()))
        except Exception:
            pass
    return data


def save(settings: dict) -> Path:
    """Persist the given settings dict to disk."""
    try:
        json_store.write_json(_SETTINGS_FILE, settings, indent=2)
    except Exception:
        pass
    return _SETTINGS_FILE


def reset() -> None:
    """Delete the saved settings file (revert to defaults)."""
    try:
        _SETTINGS_FILE.unlink(missing_ok=True)
    except Exception:
        pass

