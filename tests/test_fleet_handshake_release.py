"""fleet_handshake_release: release only provably-stale fleet-offload blocks."""
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import fleet_handshake_release as fhr  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, title text, status text, worker_pid integer);
create table task_comments (task_id text, author text, body text, created_at integer);
create table task_events (id integer primary key autoincrement, task_id text,
                          run_id integer, kind text, payload text, created_at integer);
"""

NOW = int(time.time())
TTL = 1800


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    db = boards / "b" / "kanban.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    for tid, wp in [("t_orphan", None), ("t_held_dead", None), ("t_recent", None),
                    ("t_livebeat", None), ("t_worker", 999)]:
        c.execute("insert into tasks values (?,?,?,?)", (tid, tid, "blocked", wp))
        c.execute("insert into task_events (task_id,kind,payload,created_at) "
                  "values (?,'blocked','fleet-offload:node-b',?)", (tid, NOW - 9000))
    c.commit()
    c.close()
    return boards, db


def _state():
    return {
        "advertised": {
            "b:t_orphan": {"task": "t_orphan", "held": None},
            "b:t_held_dead": {"task": "t_held_dead", "held": "node-b"},
            "b:t_recent": {"task": "t_recent", "held": None},
            "b:t_livebeat": {"task": "t_livebeat", "held": "node-b"},
            "b:t_worker": {"task": "t_worker", "held": None},
        },
        "claims": {"b:t_recent": [{"node": "node-b", "ts": NOW - 10}]},
        "running": {"b:t_livebeat": {"node": "node-b", "ts": NOW - 5}},
        "hold_denied": {},
    }


def test_find_stale(tmp_path, monkeypatch):
    boards, _ = _mk(tmp_path)
    monkeypatch.setattr(fhr, "BOARDS", boards)
    rows = fhr.find_stale(_state(), NOW, TTL)
    ids = {r["id"] for r in rows}
    assert ids == {"t_orphan", "t_held_dead"}
    orphan = next(r for r in rows if r["id"] == "t_orphan")
    assert orphan["orphan"] is True
    dead = next(r for r in rows if r["id"] == "t_held_dead")
    assert dead["orphan"] is False


def test_release_apply(tmp_path, monkeypatch):
    boards, _ = _mk(tmp_path)
    monkeypatch.setattr(fhr, "BOARDS", boards)
    state = _state()
    rows = fhr.find_stale(state, NOW, TTL)

    calls = []

    def fake_unblock(board, tid):
        calls.append((board, tid))
        return True, "Unblocked"

    rel = fhr.release(rows, state, apply=True, ttl=TTL, now=NOW,
                      unblock_fn=fake_unblock)
    assert {r["id"] for r in rel if r["applied"]} == {"t_orphan", "t_held_dead"}
    assert set(calls) == {("b", "t_orphan"), ("b", "t_held_dead")}
    # denied marker prevents immediate re-hold; stale held cleared
    assert state["hold_denied"]["t_orphan"]["node-b"] == NOW + TTL
    assert state["advertised"]["b:t_held_dead"]["held"] is None


def test_dry_run_touches_nothing(tmp_path, monkeypatch):
    boards, _ = _mk(tmp_path)
    monkeypatch.setattr(fhr, "BOARDS", boards)
    state = _state()
    rows = fhr.find_stale(state, NOW, TTL)
    rel = fhr.release(rows, state, apply=False, ttl=TTL, now=NOW)
    assert all(r["applied"] is False for r in rel)
    assert state["hold_denied"] == {}
    assert state["advertised"]["b:t_held_dead"]["held"] == "node-b"
