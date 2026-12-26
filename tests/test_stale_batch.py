"""stale_batch: manifest-driven move and grace-period archive."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import stale_batch as sb  # noqa: E402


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
            "INSERT INTO tasks VALUES(?,?,?,?,?,NULL,NULL,NULL,0,NULL,NULL,NULL,?,NULL)",
            (t["id"], t.get("title", t["id"]), t["status"],
             t.get("block_kind"), t.get("created_at", time.time()),
             t.get("created_by")),
        )
    c.commit()
    c.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    boards = tmp_path / "boards"
    _db(boards / "active" / "kanban.db", [
        {"id": "t_a", "status": "ready", "created_by": "auto-decomposer"},
        {"id": "t_b", "status": "todo", "created_by": "auto-decomposer"},
        {"id": "t_manual", "status": "ready", "created_by": "user"},
    ])
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"rows": [
        {"board": "active", "id": "t_a", "status": "ready"},
        {"board": "active", "id": "t_b", "status": "todo"},
        {"board": "active", "id": "t_manual", "status": "ready"},
    ]}))
    monkeypatch.setattr(sb, "BOARDS", boards)
    monkeypatch.setattr(sb, "LOG", tmp_path / "batch.jsonl")
    return sb, boards, report, tmp_path


def test_move_is_manifest_driven_and_skips_nothing(env):
    sb, boards, report, tmp = env
    manifest = tmp / "batch.json"
    args = type("A", (), {"manifest": str(manifest),
                          "from_report": str(report),
                          "batch_id": "b1", "reason": "test",
                          "grace_days": 14.0, "apply": True,
                          "json": False})()
    assert sb.cmd_move(args) == 0
    data = json.loads(manifest.read_text())
    assert data["count"] == 3
    c = sqlite3.connect(boards / "active" / "kanban.db")
    rows = dict(c.execute("select id,status from tasks"))
    kinds = dict(c.execute("select id,block_kind from tasks"))
    c.close()
    assert rows == {"t_a": "blocked", "t_b": "blocked", "t_manual": "blocked"}
    assert all(v == "stale" for v in kinds.values())


def test_archive_respects_grace_and_approval(env):
    sb, boards, report, tmp = env
    manifest = tmp / "batch.json"
    args = type("A", (), {"manifest": str(manifest),
                          "from_report": str(report),
                          "batch_id": "b1", "reason": "test",
                          "grace_days": 14.0, "apply": True,
                          "json": False})()
    sb.cmd_move(args)
    data = json.loads(manifest.read_text())
    for e in data["entries"]:
        e["archive_after"] = time.time() - 1
    manifest.write_text(json.dumps(data))
    # operator approves t_a back to ready
    c = sqlite3.connect(boards / "active" / "kanban.db")
    c.execute("update tasks set status='ready',block_kind=NULL where id='t_a'")
    c.commit(); c.close()
    arc = type("A", (), {"manifest": str(manifest), "apply": True,
                          "json": False})()
    assert sb.cmd_archive(arc) == 0
    c = sqlite3.connect(boards / "active" / "kanban.db")
    rows = dict(c.execute("select id,status from tasks"))
    c.close()
    assert rows["t_a"] == "ready"
    assert rows["t_b"] == "archived"
    assert rows["t_manual"] == "archived"
