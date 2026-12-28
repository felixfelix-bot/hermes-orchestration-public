#!/usr/bin/env python3
"""Tests for the WS4 session hygiene report."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "session_hygiene_report",
    ROOT / "scripts" / "fleet" / "session_hygiene_report.py")
sh = importlib.util.module_from_spec(SPEC)
sys.modules["session_hygiene_report"] = sh
SPEC.loader.exec_module(sh)


def _db(path: Path, rows: list[tuple]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE sessions (
        id TEXT PRIMARY KEY, session_key TEXT, display_name TEXT, title TEXT,
        started_at REAL, last_activity_at REAL, message_count INTEGER,
        input_tokens INTEGER, output_tokens INTEGER,
        compression_ineffective_count INTEGER,
        compression_failure_error TEXT, archived INTEGER)""")
    con.executemany(
        "INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return path


def test_scan_flags_long_and_compression_failed(tmp_path):
    now = 1_000_000.0
    db = _db(tmp_path / "profiles" / "manager" / "state.db", [
        ("s1", "k1", "Manager", "long", now - 3 * 86400, now, 500, 250_000,
         0, 2, "", 0),
        ("s2", "k2", "Worker", "clean", now - 60, now, 10, 1_000, 0, 0, "", 0),
        ("s3", "k3", "Archived", "old", now - 10 * 86400, now, 999, 999_999,
         0, 5, "boom", 1),
    ])
    rows = sh.scan_db(db, now=now)
    assert len(rows) == 1
    assert rows[0]["session_id"] == "s1"
    assert any("messages" in r for r in rows[0]["reasons"])
    assert any("compression" in r for r in rows[0]["reasons"])


def test_scan_reports_missing_profiles_dir(tmp_path):
    rep = sh.scan(tmp_path / "missing")
    assert rep["scanned"] == 0 and rep["errors"]


def test_scan_multiple_profiles(tmp_path):
    root = tmp_path / "profiles"
    now = 1_000_000.0
    _db(root / "a" / "state.db", [
        ("s1", "k", "A", "t", now - 3 * 86400, now, 400, 0, 0, 0, "", 0)])
    _db(root / "b" / "state.db", [
        ("s2", "k", "B", "t", now - 60, now, 1, 0, 0, 0, "", 0)])
    rep = sh.scan(root, now=now)
    assert rep["scanned"] == 2 and rep["flagged_count"] == 1


def test_fail_on_flagged_exit_code(tmp_path, capsys):
    root = tmp_path / "profiles"
    now = time.time()
    _db(root / "a" / "state.db", [
        ("s1", "k", "A", "t", now - 3 * 86400, now, 400, 0, 0, 0, "", 0)])
    rc = sh._main(["--profiles-dir", str(root), "--fail-on-flagged"])
    assert rc == 2
    assert "flagged_sessions=1" in capsys.readouterr().out
