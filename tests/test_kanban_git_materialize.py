#!/usr/bin/env python3
"""Tests for kanban_git.materialize (G1/G2): create boards+tasks on a fresh node.

materialize is the counterpart to export: it must insert tasks idempotently,
preserve status, and never carry runtime-only columns (so a pulled task is not
pre-claimed).
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location("kanban_git", HERE / "kanban_git.py")
kg = importlib.util.module_from_spec(spec)
sys.modules["kanban_git"] = kg
spec.loader.exec_module(kg)

SCHEMA = """
CREATE TABLE tasks (
  id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, status TEXT NOT NULL,
  created_at INTEGER, workspace_kind TEXT NOT NULL DEFAULT 'scratch',
  worker_pid INTEGER, idempotency_key TEXT,
  urgency TEXT, urgency_deadline INTEGER, urgency_set_at INTEGER, urgency_source TEXT
);
"""


def _mk(tmp_path):
    repo = tmp_path / "repo"
    root = tmp_path / "boards"
    (repo / "boards" / "b1" / "tasks").mkdir(parents=True)
    (repo / "boards" / "b1" / "board.json").write_text(json.dumps({"slug": "b1", "name": "B1"}))
    (root / "b1").mkdir(parents=True)
    db = root / "b1" / "kanban.db"
    sqlite3.connect(db).executescript(SCHEMA)
    return repo, root, db


def _task(tid, status="ready", **kw):
    d = {"id": tid, "title": f"T {tid}", "status": status, "created_at": 1, **kw}
    return d


def test_materialize_inserts_and_nulls_runtime_cols(tmp_path):
    repo, root, db = _mk(tmp_path)
    (repo / "boards" / "b1" / "tasks" / "t1.json").write_text(
        json.dumps(_task("t1", worker_pid=999, claim_lock="x")))
    st = kg.materialize(repo, root, apply=True)
    assert st["tasks_created"] == 1
    row = sqlite3.connect(db).execute(
        "SELECT id,status,worker_pid FROM tasks WHERE id='t1'").fetchone()
    assert row == ("t1", "ready", None)          # runtime col NOT materialized


def test_materialize_is_idempotent(tmp_path):
    repo, root, db = _mk(tmp_path)
    (repo / "boards" / "b1" / "tasks" / "t1.json").write_text(json.dumps(_task("t1")))
    assert kg.materialize(repo, root, apply=True)["tasks_created"] == 1
    assert kg.materialize(repo, root, apply=True)["tasks_created"] == 0


def test_materialize_preserves_local_edit(tmp_path):
    repo, root, db = _mk(tmp_path)
    (repo / "boards" / "b1" / "tasks" / "t1.json").write_text(json.dumps(_task("t1")))
    kg.materialize(repo, root, apply=True)
    with sqlite3.connect(db) as c:
        c.execute("UPDATE tasks SET status='done' WHERE id='t1'")
    kg.materialize(repo, root, apply=True)       # repo still says 'ready'
    assert sqlite3.connect(db).execute(
        "SELECT status FROM tasks WHERE id='t1'").fetchone()[0] == "done"


def test_mismatched_dry_run_writes_nothing(tmp_path):
    repo, root, db = _mk(tmp_path)
    (repo / "boards" / "b1" / "tasks" / "t1.json").write_text(json.dumps(_task("t1")))
    st = kg.materialize(repo, root, apply=False)
    assert st["tasks_created"] == 1
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_heals_urgency_and_releases_parked(tmp_path):
    repo, root, db = _mk(tmp_path)
    # Task already present with NULL urgency, parked by the gate.
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO tasks(id,title,status,created_at,urgency_source) "
                  "VALUES('t1','T','scheduled',1,'urgency-unclassified')")
    (repo / "boards" / "b1" / "tasks" / "t1.json").write_text(
        json.dumps(_task("t1", status="ready", urgency="soon")))
    st = kg.materialize(repo, root, apply=True)
    row = sqlite3.connect(db).execute(
        "SELECT urgency,status FROM tasks WHERE id='t1'").fetchone()
    assert row == ("soon", "ready")              # healed + released
    assert st["healed"] == 1


def test_missing_board_reported(tmp_path):
    repo, root, _ = _mk(tmp_path)
    (repo / "boards" / "b2" / "tasks").mkdir(parents=True)
    (repo / "boards" / "b2" / "tasks" / "x.json").write_text(json.dumps(_task("x")))
    st = kg.materialize(repo, root, apply=False)   # dry-run avoids CLI
    assert st["boards_created"] == 1 and st["tasks_created"] >= 1
