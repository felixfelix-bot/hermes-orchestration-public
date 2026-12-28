"""Tests for stale_work_guard.py (project lifecycle + stale queue)."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import stale_work_guard as sg  # noqa: E402


def _db(path: Path, tasks):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY,title TEXT,status TEXT,"
        "block_kind TEXT,created_at REAL,started_at REAL,worker_pid INTEGER,"
        "last_failure_error TEXT,consecutive_failures INTEGER,"
        "claim_lock TEXT,claim_expires REAL,last_heartbeat_at REAL,"
        "created_by TEXT,idempotency_key TEXT)"
    )
    c.execute(
        "CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "task_id TEXT,run_id INTEGER,kind TEXT,payload TEXT,created_at TEXT)"
    )
    for t in tasks:
        c.execute(
            "INSERT INTO tasks(id,title,status,block_kind,created_at,worker_pid,"
            "consecutive_failures,created_by) VALUES(?,?,?,?,?,?,?,?)",
            (t["id"], t.get("title", t["id"]), t["status"],
             t.get("block_kind"), t.get("created_at", time.time()),
             t.get("worker_pid"), t.get("fails", 0),
             t.get("created_by")),
        )
    c.commit()
    c.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    boards = tmp_path / "boards"
    projects = tmp_path / "projects.json"
    projects.write_text(json.dumps({
        "defaults": {"review_ttl_days": 7, "code_ttl_days": 14,
                     "hard_cap_days": 14},
        "projects": {
            "market": {
                "status": "archived",
                "boards": ["market"],
                "repos": ["market"],
                "ttl_days": 7,
                "hard_cap_days": 14,
            },
            "active": {"status": "active", "boards": ["active"]},
        },
    }))
    for b, tasks in {
        "market": [
            {"id": "t_ready", "status": "ready"},
            {"id": "t_blocked", "status": "blocked", "block_kind": "needs_input"},
            {"id": "t_running", "status": "running", "worker_pid": 999999},
            {"id": "t_done", "status": "done"},
            {"id": "t_arch", "status": "archived"},
            {"id": "t_backlog", "status": "backlog"},
            {"id": "t_completed", "status": "completed"},
        ],
        "active": [{"id": "t_live", "status": "ready"}],
    }.items():
        (boards / b).mkdir(parents=True)
        (boards / b / "board.json").write_text(json.dumps({"slug": b}))
        _db(boards / b / "kanban.db", tasks)
    monkeypatch.setattr(sg, "BOARDS", boards)
    monkeypatch.setattr(sg, "PROJECTS", projects)
    monkeypatch.setattr(sg, "LOG", tmp_path / "stale.jsonl")
    if sg._prov is not None:
        monkeypatch.setattr(sg._prov, "PATH", tmp_path / "provenance.json")
    return sg, boards


def test_project_for_board(env):
    sg, _ = env
    assert sg.project_for_board("market")[0] == "market"
    assert sg.project_for_board("active")[0] == "active"
    assert sg.project_for_board("unknown")[0] == ""


def test_archived_project_is_stale(env):
    sg, _ = env
    task = {"id": "x", "status": "ready", "created_at": time.time()}
    assert sg.stale_reason("market", task) .startswith("project_archived")
    assert sg.stale_reason("active", task) is None


def test_backfill_moves_nonterminal_to_stale(env):
    sg, boards = env
    args = type("A", (), {"project": "market", "apply": True})()
    assert sg.cmd_backfill(args) == 0
    c = sqlite3.connect(boards / "market" / "kanban.db")
    rows = dict(c.execute("select id,status from tasks").fetchall())
    assert rows["t_ready"] == "blocked"
    assert rows["t_blocked"] == "blocked"
    assert rows["t_running"] == "blocked"
    assert rows["t_done"] == "done"
    assert rows["t_arch"] == "archived"
    assert rows["t_backlog"] == "blocked"
    assert rows["t_completed"] == "completed"
    kinds = dict(c.execute("select id,block_kind from tasks").fetchall())
    assert kinds["t_backlog"] == "stale"
    assert kinds["t_ready"] == "stale"
    assert kinds["t_running"] == "stale"
    ev = c.execute("select count(*) from task_events where kind='blocked'").fetchone()[0]
    assert ev >= 4
    c.close()


def test_backfill_does_not_touch_active_project(env):
    sg, boards = env
    args = type("A", (), {"project": "active", "apply": True})()
    assert sg.cmd_backfill(args) == 0
    c = sqlite3.connect(boards / "active" / "kanban.db")
    assert c.execute("select status from tasks where id='t_live'").fetchone()[0] == "ready"
    c.close()


def test_check_returns_stale(env):
    sg, _ = env
    args = type("A", (), {"board": "market", "task": "t_ready", "json": False})()
    assert sg.cmd_check(args) == 1
    args = type("A", (), {"board": "active", "task": "t_live", "json": False})()
    assert sg.cmd_check(args) == 0


def test_approve_reopens(env):
    sg, boards = env
    args = type("A", (), {"board": "market", "task": "t_ready", "ttl": "7d"})()
    assert sg.cmd_approve(args) == 0
    c = sqlite3.connect(boards / "market" / "kanban.db")
    row = c.execute("select status,block_kind from tasks where id='t_ready'").fetchone()
    assert row == ("ready", None)
    c.close()


def test_live_worker_is_not_overwritten(env):
    sg, boards = env
    # Use our own pid so the liveness check sees a live process.
    import os
    c = sqlite3.connect(boards / "market" / "kanban.db")
    c.execute("update tasks set worker_pid=? where id='t_running'", (os.getpid(),))
    c.commit(); c.close()
    args = type("A", (), {"project": "market", "apply": True})()
    assert sg.cmd_backfill(args) == 0
    c = sqlite3.connect(boards / "market" / "kanban.db")
    assert c.execute("select status from tasks where id='t_running'").fetchone()[0] == "running"
    c.close()


def test_list_json(env):
    sg, _ = env
    args = type("A", (), {"project": "market", "json": True})()
    assert sg.cmd_list(args) == 0
