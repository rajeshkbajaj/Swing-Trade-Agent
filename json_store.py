"""Crash-safe JSON persistence shared by every cache, log and state file."""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any


def write_json(path: Path | str, payload: Any, **dumps_kwargs: Any) -> None:
    """Write `payload` atomically: readers see the old file or the new one, never half of it.

    A unique temp file per call keeps concurrent writers (Streamlit threads, backfills)
    from interleaving. Raises OSError/TypeError like `Path.write_text` so callers keep
    their existing error handling.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, **dumps_kwargs)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # Windows refuses to replace a file another thread has open for reading.
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
