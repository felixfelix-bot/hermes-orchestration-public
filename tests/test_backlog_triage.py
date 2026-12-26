"""Tests for the chain-aware backlog triage tool."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import backlog_triage as bt  # noqa: E402


def _board(tmp_path, name, tasks, links=()):
    d = tmp_path / name
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "kanban.db")
    con.execute("""CREATE TABLE tasks (
        id TEXT PRIMARY KEY, title TEXT, body TEXT, status TEXT,
        priority INTEGER, urgency TEXT, assignee TEXT, created_at REAL,
        workspace_path TEXT, block_kind TEXT, block_recurrences INTEGER,
        consecutive_failures INTEGER, last_failure_error TEXT)""")
    con.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT)")
    con.execute("CREATE TABLE task_events (task_id TEXT, created_at REAL)")
    con.execute("CREATE TABLE task_comments (task_id TEXT, created_at REAL)")
    con.execute("CREATE TABLE task_runs (task_id TEXT, started_at REAL)")
    con.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    tasks)
    con.executemany("INSERT INTO task_links VALUES (?,?)", links)
    con.commit()
    con.close()


def _cfg(**over):
    cfg = dict(bt.DEFAULTS)
    cfg.update(over)
    return cfg


def test_duplicates_probe_and_repairs(tmp_path):
    _board(tmp_path, "b", [
        ("t1", "Duplicate card", "", "ready", 1, "soon", "worker-base", 100, None, None, 0, 0, None),
        ("t2", "Duplicate card", "", "ready", 1, "soon", "worker-base", 200, None, None, 0, 0, None),
        ("t6", "Stale home", "", "ready", 1, "soon", "worker-base", 100, "/home/fleet/x", None, 0, 0, None),
        ("t8", "TRACKING: cleanup", "", "ready", 1, "batch", "worker-base", 100, None, None, 0, 0, None),
        ("t9", "Parent", "", "done", 1, "soon", "worker-base", 50, None, None, 0, 0, None),
        ("t7", "Child", "", "blocked", 1, "soon", "worker-base", 60, None, "completion", 0, 0, None),
    ], [("t9", "t7")])
    _board(tmp_path, "zz-tx-probe", [
        ("p1", "probe card", "", "ready", 0, "soon", "worker-base", 100, None, None, 0, 0, None),
        ("p2", "probe card parent", "", "ready", 0, "soon", "worker-base", 100, None, None, 0, 0, None),
        ("p3", "probe child", "", "ready", 0, "soon", "worker-base", 100, None, None, 0, 0, None),
    ], [("p2", "p3")])
    rep = bt.analyze(_cfg(), board_root=tmp_path)
    actions = {(a["board"], a["task_id"], a["bucket"]) for a in rep["actions"]}
    assert ("b", "t1", "exact_duplicate") in actions  # t2 is newer and kept
    assert ("zz-tx-probe", "p1", "probe_test") in actions
    assert ("zz-tx-probe", "p2", "probe_test") not in actions  # active child
    assert rep["summary"]["stale_home"] == 1
    assert rep["summary"]["parents_done"] == 1
    assert rep["summary"]["tracking"] >= 1


def test_apply_only_safe_buckets_and_audit(tmp_path):
    _board(tmp_path, "b", [
        ("t1", "Duplicate card", "", "ready", 1, "soon", "worker-base", 100, None, None, 0, 0, None),
        ("t2", "Duplicate card", "", "ready", 1, "soon", "worker-base", 200, None, None, 0, 0, None),
        ("t8", "TRACKING: cleanup", "", "ready", 1, "batch", "worker-base", 100, None, None, 0, 0, None),
    ])
    rep = bt.analyze(_cfg(), board_root=tmp_path)
    calls = []
    done = bt.apply(rep, _cfg(), archive_fn=lambda b, t, r: calls.append((b, t)),
                    audit_path=tmp_path / "audit.jsonl")
    assert calls == [("b", "t1")]
    assert done[0]["status"] == "applied"
    assert (tmp_path / "audit.jsonl").exists()
    assert json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[0])["task_id"] == "t1"


def test_protected_board_is_skipped(tmp_path):
    _board(tmp_path, "fleet", [
        ("t1", "probe card", "", "ready", 0, "soon", "worker-base", 100, None, None, 0, 0, None),
    ])
    rep = bt.analyze(_cfg(), board_root=tmp_path)
    assert not rep["actions"]
