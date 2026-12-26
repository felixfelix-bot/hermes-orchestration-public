"""Dispatch/PR gates + provenance + report mode for stale_work_guard."""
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
            "market": {"status": "archived", "boards": ["market"],
                       "ttl_days": 7, "hard_cap_days": 14},
            "active": {"status": "active", "boards": ["active"]},
        },
    }))
    for b, tasks in {
        "market": [
            {"id": "t_ready", "status": "ready"},
            {"id": "t_running", "status": "running"},
        ],
        "active": [
            {"id": "t_live", "status": "ready"},
            {"id": "t_running", "status": "running"},
            {"id": "t_old", "status": "ready",
             "created_at": time.time() - 30 * 86400,
             "created_by": "auto-decomposer"},
        ],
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


def test_gate_blocks_archived_project(env):
    sg, _ = env
    allowed, reason = sg.task_gate("market", "t_ready")
    assert not allowed
    assert reason.startswith("project_archived")


def test_gate_allows_active_ready_card(env):
    sg, _ = env
    assert sg.task_gate("active", "t_live") == (True, "ok")


def test_gate_blocks_stale_queue(env):
    sg, boards = env
    c = sqlite3.connect(boards / "active" / "kanban.db")
    c.execute("update tasks set status='blocked', block_kind='stale' "
              "where id='t_running'")
    c.commit()
    c.close()
    allowed, reason = sg.task_gate("active", "t_running",
                                   allowed_statuses=("running", "blocked"))
    assert not allowed
    assert reason == "stale_queue"


def test_gate_blocks_expired_card(env):
    sg, _ = env
    allowed, reason = sg.task_gate("active", "t_old")
    assert not allowed
    assert reason.startswith("card_expired")


def test_gate_does_not_block_running_when_requested(env):
    sg, _ = env
    assert sg.task_gate("active", "t_running",
                        allowed_statuses=("ready", "running")) == (True, "ok")


def test_provenance_marks_terminal_source(env):
    sg, _ = env
    assert sg._prov is not None
    sg._prov.record("active", "t_live", source="owner/repo#7",
                    source_state="merged", source_type="pr")
    allowed, reason = sg.task_gate("active", "t_live")
    assert not allowed
    assert reason == "source_terminal"


def test_report_mode_writes_candidates_without_mutating(env, tmp_path):
    sg, _ = env
    out = tmp_path / "report.json"
    args = type("A", (), {"active_only": True, "json": False,
                          "write": str(out)})()
    assert sg.cmd_report(args) == 0
    payload = json.loads(out.read_text())
    assert payload["count"] >= 1
    assert any(r["id"] == "t_old" for r in payload["rows"])
    c = sqlite3.connect(sg.BOARDS / "active" / "kanban.db")
    assert c.execute("select status from tasks where id='t_old'").fetchone()[0] == "ready"
    c.close()


def test_operator_approval_overrides_generated_ttl(env):
    sg, _ = env
    assert sg._prov is not None
    assert sg.task_gate("active", "t_old")[0] is False
    sg._prov.record("active", "t_old", approved_until=time.time() + 3600)
    assert sg.task_gate("active", "t_old") == (True, "ok")


def test_approve_command_writes_ttl_override(env):
    sg, _ = env
    args = type("A", (), {"board": "active", "task": "t_old", "ttl": "2h"})()
    assert sg.cmd_approve(args) == 0
    rec = sg._prov.get("active", "t_old")
    assert rec.get("approved_until", 0) > time.time() + 7000
    assert sg.task_gate("active", "t_old") == (True, "ok")


def test_report_excludes_cards_already_in_stale_queue(env, tmp_path):
    sg, boards = env
    c = sqlite3.connect(boards / "active" / "kanban.db")
    c.execute("update tasks set status='blocked', block_kind='stale' "
              "where id='t_running'")
    c.commit()
    c.close()
    out = tmp_path / "report.json"
    args = type("A", (), {"active_only": True, "json": False,
                          "write": str(out)})()
    assert sg.cmd_report(args) == 0
    payload = json.loads(out.read_text())
    assert payload["already_stale"] >= 1
    assert all(r["id"] != "t_running" for r in payload["rows"])
