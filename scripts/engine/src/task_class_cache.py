#!/usr/bin/env python3
"""Read the async classification cache from dispatch without calling a model.

This is intentionally a read-only SQLite lookup, not an import of the worker:
the cache schema is the contract between WS5A (producer) and WS3 (consumer).
A missing/stale row returns None; dispatch then uses the deterministic fallback.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

DEFAULT_CACHE = Path.home() / ".hermes" / "bot" / "classifications.db"


def lookup_task_class(board: str, task_id: str, cache_db: str | None = None,
                      stale_after_s: float = 900.0,
                      now: float | None = None) -> dict | None:
    """Return the latest fresh cached classification, or None."""
    p = Path(cache_db or DEFAULT_CACHE).expanduser()
    if not p.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute(
                "SELECT * FROM task_classifications WHERE board=? AND task_id=? "
                "AND status='ok' ORDER BY classified_at DESC LIMIT 1",
                (board, task_id)).fetchone()
        finally:
            con.close()
    except Exception:
        return None
    if row is None:
        return None
    out = dict(row)
    try:
        age = float(now if now is not None else time.time()) \
            - float(out.get("classified_at") or 0)
    except (TypeError, ValueError):
        return None
    if age < 0 or age > float(stale_after_s):
        return None
    return out
