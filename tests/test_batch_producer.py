"""Tests for the answer-only batch producer."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import batch_producer as bp  # noqa: E402
import openrouter_batch as ob  # noqa: E402


def _setup(tmp_path):
    board = tmp_path / "boards" / "b"
    board.mkdir(parents=True)
    bdb = board / "kanban.db"
    con = sqlite3.connect(bdb)
    con.execute("""CREATE TABLE tasks (
        id TEXT PRIMARY KEY, title TEXT, body TEXT, status TEXT,
        priority INTEGER, urgency TEXT, assignee TEXT, workspace_path TEXT,
        created_at INTEGER)""")
    con.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT)")
    rows = [
        ("t1", "Write the docs", "Explain the design.", "ready", 0, "batch", "worker-base", None, 1),
        ("t2", "Fix the code", "Change the parser.", "ready", 0, "soon", "worker-base", None, 1),
        ("t3", "TRACKING: docs", "gated, do not dispatch", "ready", 0, "batch", "worker-base", None, 1),
        ("t4", "Parent docs", "A parent.", "ready", 0, "soon", "worker-base", None, 1),
        ("t5", "Child work", "Blocked by parent.", "ready", 0, "soon", "worker-base", None, 1),
        ("t6", "Urgent docs", "Too important for batch.", "ready", 2, "now", "worker-base", None, 1),
    ]
    con.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)", rows)
    con.execute("INSERT INTO task_links VALUES ('t4','t5')")
    con.commit()
    con.close()
    cache = tmp_path / "classifications.db"
    con = sqlite3.connect(cache)
    con.execute("""CREATE TABLE task_classifications (
        board TEXT, task_id TEXT, content_hash TEXT, task_class TEXT,
        confidence REAL, priority INTEGER, batch_eligible INTEGER,
        batch_confidence REAL, status TEXT, classified_at REAL)""")
    for tid, cls, prio, eligible, conf in (
            ("t1", "docs", 0, 1, 0.9),
            ("t2", "coding", 0, 1, 0.9),
            ("t3", "docs", 0, 1, 0.9),
            ("t4", "docs", 0, 1, 0.9),
            ("t5", "docs", 0, 1, 0.9),
            ("t6", "docs", 2, 1, 0.9)):
        con.execute("INSERT INTO task_classifications VALUES "
                    "('b',?,?,?,?,?,?,?,'ok',1)",
                    (tid, "h" + tid, cls, 0.9, prio, eligible, conf))
    con.commit()
    con.close()
    return bdb, cache


def _cfg(**over):
    cfg = dict(bp.DEFAULTS)
    cfg.update(over)
    return cfg


def test_selects_only_answer_only_background_cards(tmp_path):
    bdb, cache = _setup(tmp_path)
    cards = bp.select_cards(_cfg(), boards=["b"], cache_db=cache,
                            board_root=tmp_path / "boards", state={})
    ids = {c["task_id"] for c in cards}
    assert ids == {"t1"}  # coding, tracking, active-child, and p2 are excluded


def test_dry_run_enqueues_nothing(tmp_path):
    bdb, cache = _setup(tmp_path)
    calls = []
    recs = bp.produce(_cfg(), apply=False, boards=["b"], cache_db=cache,
                      board_root=tmp_path / "boards",
                      state_path=tmp_path / "state.json",
                      enqueue_fn=lambda *a, **k: calls.append(1))
    assert [r["action"] for r in recs] == ["would-enqueue"]
    assert recs[0]["model"] == ob.DEFAULT_MODEL
    assert calls == []


def test_apply_enqueues_with_card_metadata_and_holds(tmp_path):
    bdb, cache = _setup(tmp_path)
    enq, blocked = [], []

    def fake_enqueue(requests, **kw):
        enq.append((requests, kw))
        return "bq-test"

    recs = bp.produce(_cfg(), apply=True, boards=["b"], cache_db=cache,
                      board_root=tmp_path / "boards",
                      state_path=tmp_path / "state.json",
                      enqueue_fn=fake_enqueue,
                      block_fn=lambda b, t, r: blocked.append((b, t, r)))
    assert recs[0]["action"] == "enqueued"
    assert recs[0]["job_id"] == "bq-test"
    assert enq and enq[0][1]["meta"]["cards"][0]["task_id"] == "t1"
    assert blocked and blocked[0][1] == "t1"
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["b/t1"]["job_id"] == "bq-test"


def test_daily_cap_stops_production(tmp_path):
    bdb, cache = _setup(tmp_path)
    state = {"b/t9": {"job_id": "old", "content_hash": "x",
                      "enqueued_at": 9e9, "status": "queued"}}
    (tmp_path / "state.json").write_text(json.dumps(state))
    recs = bp.produce(_cfg(max_jobs_per_day=1), apply=True, boards=["b"],
                      cache_db=cache, board_root=tmp_path / "boards",
                      state_path=tmp_path / "state.json",
                      enqueue_fn=lambda *a, **k: "nope")
    assert recs == []


def test_prompt_truncation(tmp_path):
    cfg = _cfg(max_prompt_chars=50)
    req = bp.build_request({"board": "b", "task_id": "t1",
                            "title": "T", "body": "x" * 500,
                            "task_class": "docs"}, cfg)
    user = req["messages"][1]["content"]
    assert "[truncated]" in user
    assert len(user) <= 50 + len("\n\n[truncated]")
