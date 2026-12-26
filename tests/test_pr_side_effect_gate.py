"""PR side-effect gate tests (retired project / stale card)."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import pr_side_effect_gate as psg  # noqa: E402


def _db(path: Path, task_id: str, status: str, block_kind=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY,title TEXT,status TEXT,"
        "block_kind TEXT,created_at REAL,started_at REAL,worker_pid INTEGER,"
        "last_failure_error TEXT,consecutive_failures INTEGER,"
        "claim_lock TEXT,claim_expires REAL,last_heartbeat_at REAL,"
        "created_by TEXT,idempotency_key TEXT)"
    )
    c.execute("INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
              (task_id, "title", status, block_kind, time.time(), None, None, None,
               0, None, None, None, None, None))
    c.commit()
    c.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    boards = tmp_path / "boards"
    _db(boards / "market" / "kanban.db", "t_ready", "ready")
    _db(boards / "active" / "kanban.db", "t_live", "running")
    projects = tmp_path / "projects.json"
    projects.write_text(json.dumps({
        "projects": {
            "market": {"status": "archived", "boards": ["market"],
                       "allow_pr_followups": False},
            "active": {"status": "active", "boards": ["active"]},
        }
    }))
    monkeypatch.setattr(psg, "BOARDS", boards)
    monkeypatch.setattr(psg.sg, "BOARDS", boards)
    monkeypatch.setattr(psg.sg, "PROJECTS", projects)
    return psg


def test_archived_project_is_blocked(env):
    allowed, reason = env.check("market", "t_ready")
    assert not allowed
    assert reason.startswith("project_archived")


def test_active_running_card_is_allowed(env):
    assert env.check("active", "t_live") == (True, "ok")


def test_no_card_context_is_operator_shell(env):
    assert env.check("", "") == (True, "no-card-context")
