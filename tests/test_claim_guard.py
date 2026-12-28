"""Tests for claim_guard.py (claim-attempt cap)."""
from __future__ import annotations

import datetime as dt
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import claim_guard as cg  # noqa: E402


def _db(path: Path, claims: int, age_days: float = 0):
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path)
    c.execute("DROP TABLE IF EXISTS tasks")
    c.execute("DROP TABLE IF EXISTS task_events")
    c.execute("DROP TABLE IF EXISTS task_links")
    c.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY,title TEXT,status TEXT,"
              "model_override TEXT,worker_pid INTEGER)")
    c.execute("CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT,"
              "task_id TEXT,kind TEXT,payload TEXT,created_at TEXT)")
    c.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT)")
    c.execute("INSERT INTO tasks VALUES('t_loop','loop card','running',NULL,NULL)")
    c.execute("INSERT INTO tasks VALUES('t_fine','fine card','ready',NULL,NULL)")
    ts = time.time() - age_days * 86400
    for _ in range(claims):
        c.execute("INSERT INTO task_events(task_id,kind,created_at) VALUES(?,?,?)",
                  ("t_loop", "claimed",
                   dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")))
    c.commit()
    c.close()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    boards = tmp_path / "boards"
    _db(boards / "b" / "kanban.db", 3)
    policy = tmp_path / "policy.json"
    policy.write_text('{"boards":["b"]}')
    monkeypatch.setattr(cg, "BOARDS", boards)
    monkeypatch.setattr(cg, "POLICY", policy)
    monkeypatch.setattr(cg, "LOG", tmp_path / "claim.jsonl")
    return cg, boards


def test_detects_loop(env):
    guard, _ = env
    findings = guard.run(apply=False, threshold=3, hours=24)
    assert len(findings) == 1
    assert findings[0]["task"] == "t_loop"
    assert findings[0]["action"] == "would_park"


def test_old_claims_ignored(env, tmp_path, monkeypatch):
    guard, _ = env
    _db(tmp_path / "boards" / "b" / "kanban.db", 3, age_days=2)
    findings = guard.run(apply=False, threshold=3, hours=24)
    assert findings == []


def test_apply_parks_and_reclaims(env, monkeypatch):
    guard, _ = env
    calls = []

    def fake_hermes(*args):
        calls.append(args)
        class R:
            returncode = 0
            stdout = "ok"
            stderr = ""
        return R()

    monkeypatch.setattr(guard, "_hermes", fake_hermes)
    monkeypatch.setattr(guard, "_release_leases", lambda b, t: ["lease-1"])
    findings = guard.run(apply=True, threshold=3, hours=24)
    assert findings[0]["action"] == "parked"
    assert findings[0]["leases_released"] == ["lease-1"]
    assert any(a[0] == "kanban" and "reclaim" in a for a in calls)
    assert any(a[0] == "kanban" and "block" in a for a in calls)


def test_parent_gate_blocks_child(env):
    guard, boards = env
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.execute("INSERT INTO tasks VALUES('t_parent','parent','blocked',NULL,NULL)")
    c.execute("INSERT INTO tasks VALUES('t_child','child','ready',NULL,NULL)")
    c.execute("INSERT INTO task_links VALUES('t_parent','t_child')")
    c.commit()
    c.close()
    findings = guard.run(apply=False, threshold=10, hours=24)
    assert any(f["task"] == "t_child" and "parent gate" in f["reason"]
               for f in findings)
