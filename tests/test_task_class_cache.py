#!/usr/bin/env python3
"""Tests for the dispatch-side classification-cache lookup (WS3)."""
from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "engine" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
import task_class_cache as tcc  # noqa: E402


def _cache(path: Path, classified_at: float | None = None) -> Path:
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE task_classifications (
        board TEXT, task_id TEXT, content_hash TEXT, task_class TEXT, risk TEXT,
        axes_json TEXT, complexity REAL, projected_context_tokens INTEGER,
        estimated_turns INTEGER, review_required INTEGER, urgency_prior TEXT,
        cost_sensitivity TEXT, confidence REAL, classifier TEXT,
        model_version TEXT, status TEXT, error TEXT, classified_at REAL,
        PRIMARY KEY (board, task_id, content_hash))""")
    con.execute("INSERT INTO task_classifications VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("test", "t1", "h", "coding", "code", "{}", 0.2, 200000, 3, 1,
                 "soon", "normal", 0.9, "deterministic", "", "ok", "",
                 classified_at if classified_at is not None else time.time()))
    con.commit()
    con.close()
    return path


def test_lookup_returns_fresh_row(tmp_path):
    cache = _cache(tmp_path / "classifications.db")
    row = tcc.lookup_task_class("test", "t1", cache_db=str(cache), stale_after_s=900)
    assert row is not None
    assert row["task_class"] == "coding"
    assert row["projected_context_tokens"] == 200000


def test_lookup_rejects_stale_row(tmp_path):
    cache = _cache(tmp_path / "classifications.db", classified_at=1000.0)
    row = tcc.lookup_task_class("test", "t1", cache_db=str(cache),
                                stale_after_s=1, now=10_000.0)
    assert row is None


def test_lookup_miss_returns_none(tmp_path):
    assert tcc.lookup_task_class("nope", "nope",
                                 cache_db=str(tmp_path / "missing.db")) is None
