"""Small helpers for consistent, useful exception output."""
from __future__ import annotations

import logging
import traceback
from pathlib import Path

OUTPUT_DIR = Path(__file__).parent / "output"
LOG_PATH = OUTPUT_DIR / "errors.log"


def _ensure_logging() -> None:
    OUTPUT_DIR.mkdir(exist_ok=True)
    root = logging.getLogger()
    log_file = str(LOG_PATH.resolve())
    if any(isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None) == log_file for h in root.handlers):
        return
    handler = logging.FileHandler(log_file, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(handler)
    root.setLevel(logging.INFO)


def log_exception(context: str, exc: BaseException) -> Path:
    """Write a full traceback to output/errors.log and return the log path."""
    _ensure_logging()
    logging.getLogger("swing_trade_agent").error(
        "%s failed: %s",
        context,
        exc,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return LOG_PATH


def exception_summary(exc: BaseException) -> str:
    """Return a short, readable exception summary with the exception class name."""
    message = str(exc).strip()
    if message:
        return f"{type(exc).__name__}: {message}"
    return type(exc).__name__


def format_exception(context: str, exc: BaseException, *, include_traceback: bool = False) -> str:
    """Return concise exception text, optionally followed by a full traceback."""
    msg = f"{context}: {exception_summary(exc)}"
    if include_traceback:
        msg += "\n\n" + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    return msg


