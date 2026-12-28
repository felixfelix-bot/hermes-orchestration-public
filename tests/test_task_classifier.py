#!/usr/bin/env python3
"""Tests for the async kanban classifier cache (WS5A)."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "task_classifier", ROOT / "scripts" / "fleet" / "task_classifier.py")
tcache = importlib.util.module_from_spec(SPEC)
sys.modules["task_classifier"] = tcache
SPEC.loader.exec_module(tcache)


def _board(path: Path, rows: list[tuple]) -> Path:
    con = sqlite3.connect(path)
    con.execute("""
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT,
            status TEXT, priority INTEGER, urgency TEXT, skills TEXT,
            created_at REAL
        )""")
    con.executemany(
        "INSERT INTO tasks (id,title,body,assignee,status,priority,urgency,skills,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return path


def test_run_once_writes_cache_and_lookup(tmp_path):
    db = _board(tmp_path / "kanban.db", [
        ("t1", "Fix bug in router", "repair the forwarder", "worker", "ready",
         5, "soon", "", 0),
    ])
    cache = tmp_path / "classifications.db"
    stats = tcache.run_once(cache_db=cache, boards=[("test", db)], limit=10)
    assert stats == {"scanned": 1, "cached": 0, "classified": 1,
                     "written": 1, "errors": 0, "boards": 1}
    row = tcache.lookup("test", "t1", cache_db=cache)
    assert row is not None
    assert row["task_class"] == "coding"
    assert row["risk"] == "code"


def test_unchanged_card_is_cached_not_reclassified(tmp_path):
    db = _board(tmp_path / "kanban.db", [
        ("t1", "Update README docs", "documentation", "worker", "ready",
         2, "defer", "", 0),
    ])
    cache = tmp_path / "classifications.db"
    first = tcache.run_once(cache_db=cache, boards=[("test", db)], limit=10)
    second = tcache.run_once(cache_db=cache, boards=[("test", db)], limit=10)
    assert first["written"] == 1
    assert second["cached"] == 1 and second["written"] == 0


def test_card_edit_invalidates_cache(tmp_path):
    db = _board(tmp_path / "kanban.db", [
        ("t1", "Update README docs", "documentation", "worker", "ready",
         2, "defer", "", 0),
    ])
    cache = tmp_path / "classifications.db"
    tcache.run_once(cache_db=cache, boards=[("test", db)], limit=10)
    con = sqlite3.connect(db)
    con.execute("UPDATE tasks SET title='Fix the router bug' WHERE id='t1'")
    con.commit()
    con.close()
    stats = tcache.run_once(cache_db=cache, boards=[("test", db)], limit=10)
    assert stats["written"] == 1
    row = tcache.lookup("test", "t1", cache_db=cache)
    assert row["task_class"] == "coding"


def test_dry_run_writes_nothing(tmp_path):
    db = _board(tmp_path / "kanban.db", [
        ("t1", "Plot a figure", "", "worker", "ready", 1, "soon", "", 0),
    ])
    cache = tmp_path / "classifications.db"
    stats = tcache.run_once(cache_db=cache, boards=[("test", db)],
                            limit=10, dry_run=True)
    assert stats["classified"] == 1 and stats["written"] == 0
    assert tcache.lookup("test", "t1", cache_db=cache) is None


def test_worker_does_not_write_board_db(tmp_path):
    db = _board(tmp_path / "kanban.db", [
        ("t1", "Fix bug", "", "worker", "ready", 1, "soon", "", 0),
    ])
    before = db.read_bytes()
    tcache.run_once(cache_db=tmp_path / "c.db", boards=[("test", db)], limit=10)
    assert db.read_bytes() == before


def test_content_hash_changes_with_card_content():
    a = tcache.content_hash("title", "body", "skills", "worker")
    b = tcache.content_hash("title2", "body", "skills", "worker")
    assert a != b


def test_string_priority_is_preserved_without_crashing(tmp_path):
    db = _board(tmp_path / "kanban.db", [
        ("t1", "Task", "body", "", "ready", "high", "", "", 1),
    ])
    cache = tmp_path / "classifications.db"
    stats = tcache.run_once(cache_db=cache, boards=[("b", db)], limit=1,
                            config={})
    assert stats["written"] == 1 and stats["errors"] == 0
    got = tcache.lookup("b", "t1", cache_db=cache)
    assert got and got["raw_priority"] == 0


def test_deterministic_classifier_cases():
    cases = {
        "Fix bug in router": "coding",
        "Review PR #123 diff": "code_review",
        "Update README docs": "docs",
        "Plot proteomics figure": "plotting",
        "Review PCB schematic": "schematic_review",
        "Prove the theorem": "math",
    }
    for title, expected in cases.items():
        assert tcache.classify_card({"title": title})["task_class"] == expected


def test_role81_enables_timer_and_units_are_low_priority():
    tasks = (ROOT / "roles" / "81-kanban-classifier" / "tasks" / "main.yml").read_text()
    assert "kanban-classifier.timer" in tasks
    assert "enabled: true" in tasks
    assert "state: started" in tasks
    unit = (ROOT / "systemd" / "kanban-classifier.service").read_text()
    assert "Nice=19" in unit
    assert "MemoryMax=768M" in unit
    assert "CPUQuota=50%" in unit
