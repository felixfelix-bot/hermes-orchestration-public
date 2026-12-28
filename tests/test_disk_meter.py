#!/usr/bin/env python3
"""Tests for scripts/fleet/disk_meter.py (Phase V6.0)."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "dm", ROOT / "scripts" / "fleet" / "disk_meter.py")
dm = importlib.util.module_from_spec(spec)
sys.modules["dm"] = dm
spec.loader.exec_module(dm)


def test_du_to_gb_parses_kb():
    assert dm.du_to_gb("2097152\t/home/x\n") == 2.0
    assert dm.du_to_gb("") == 0.0
    assert dm.du_to_gb("garbage") == 0.0


def test_delta_gb_positive_when_consumed():
    assert dm.delta_gb(10_000_000_000, 4_000_000_000) == 6.0
    assert dm.delta_gb(4_000_000_000, 6_000_000_000) == -2.0


def test_suggest_reserve_uses_p90_with_margin_and_floor():
    # p90 of [1,2,3,10] (index int(0.9*3)=2) = 3; *2.0 = 6; floor 5 -> 6
    assert dm.suggest_reserve([1, 2, 3, 10], margin=2.0, floor_gb=5) == 6
    # no data -> floor
    assert dm.suggest_reserve([], margin=2.0, floor_gb=7) == 7
    # outliers ignored by p90: [1,1,1,100] p90=1 -> *2=2 -> floor 5
    assert dm.suggest_reserve([1, 1, 1, 100], margin=2.0, floor_gb=5) == 5


def test_db_roundtrip(tmp_path):
    db = tmp_path / "disk.db"
    dm.init_db(db)
    dm.record_sample(db, host="node-a", path="/", free=40_000_000_000, total=233_000_000_000)
    dm.record_run_delta(db, host="node-a", task_id="t_x", gb_used=3.5)
    rows = dm.load_run_deltas(db)
    assert rows and rows[0]["gb_used"] == 3.5
    s = dm.report(db)
    assert s["samples"] >= 1 and s["runs"] >= 1


def test_seed_history(tmp_path):
    kanban = tmp_path / "kanban.db"
    c = sqlite3.connect(kanban)
    c.execute("CREATE TABLE tasks (title TEXT, body TEXT, workspace_path TEXT)")
    ws = tmp_path / "ws1"; ws.mkdir()
    (ws / "f.bin").write_bytes(b"0" * 8192)
    c.execute("INSERT INTO tasks VALUES (?,?,?)", ("build openwrt sdk", "", str(ws)))
    c.execute("INSERT INTO tasks VALUES (?,?,?)", ("readme typo", "", None))
    c.commit(); c.close()
    db = tmp_path / "disk.db"
    s = dm.seed_history(db, kanban)
    assert s["seeded"] == 1
    rows = dm.load_run_deltas(db)
    assert rows and rows[0]["host"] == "history"



# ── snapshot corpus budget signal (2026-10-07) ────────────────────────────────
def test_snapshot_budget_flags_over_budget(tmp_path):
    prof = tmp_path / "profiles" / "manager"
    prof.mkdir(parents=True)
    (prof / "state.db.snap-1").write_bytes(b"x" * 100)
    (prof / "state.db").write_bytes(b"x" * 9)  # live DB is not the corpus
    small = dm.snapshot_budget(tmp_path / "profiles", budget_bytes=1000)
    assert small["manager"]["bytes"] == 100
    assert small["manager"]["over_budget"] is False
    big = dm.snapshot_budget(tmp_path / "profiles", budget_bytes=50)
    assert big["manager"]["over_budget"] is True


def test_snapshot_budget_empty_when_no_profiles(tmp_path):
    assert dm.snapshot_budget(tmp_path / "nope") == {}
