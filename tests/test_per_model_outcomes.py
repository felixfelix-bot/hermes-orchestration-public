#!/usr/bin/env python3
"""Tests for scripts/fleet/per_model_outcomes.py (T2)."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import per_model_outcomes as pmo  # noqa: E402


def _db(path: Path, rows: list[tuple[str, str]]):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE verification_events (id INTEGER PRIMARY KEY, "
                "status TEXT NOT NULL, model TEXT)")
    con.executemany("INSERT INTO verification_events(status, model) VALUES (?,?)", rows)
    con.commit()
    con.close()


def test_summarize_and_aggregate(tmp_path):
    a = tmp_path / "a.db"
    b = tmp_path / "b.db"
    _db(a, [("passed", "glm-5.2"), ("failed", "glm-5.2"), ("passed", "kimi-k2.7-code")])
    _db(b, [("passed", "glm-5.2"), ("passed", "")])
    agg = pmo.aggregate([str(a), str(b)])
    assert agg["glm-5.2"] == {"total": 3, "passed": 2, "pass_rate": 2 / 3}
    assert agg["kimi-k2.7-code"]["pass_rate"] == 1.0
    assert agg["(unknown)"]["total"] == 1


def test_missing_model_column_is_skipped(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE verification_events (id INTEGER PRIMARY KEY, status TEXT)")
    con.commit()
    con.close()
    assert pmo.aggregate([str(db)]) == {}


def test_cli_json(tmp_path, capsys):
    a = tmp_path / "a.db"
    _db(a, [("passed", "m1"), ("failed", "m1")])
    rc = pmo.main(["--db", str(a), "--json"])
    assert rc == 0
    import json
    out = json.loads(capsys.readouterr().out)
    assert out["m1"]["total"] == 2 and out["m1"]["passed"] == 1
