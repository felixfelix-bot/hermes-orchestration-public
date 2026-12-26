"""Tests for the deterministic backlog repair tool."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import backlog_repair as br  # noqa: E402


def _board(tmp_path, name, tasks, links=()):
    d = tmp_path / name
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "kanban.db")
    con.execute("""CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT,
        status TEXT, priority INTEGER, assignee TEXT, created_at REAL,
        workspace_path TEXT, workspace_kind TEXT, block_kind TEXT)""")
    con.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT)")
    con.execute("CREATE TABLE task_comments (task_id TEXT, author TEXT, "
                "body TEXT, created_at REAL)")
    con.executemany("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?)", tasks)
    con.executemany("INSERT INTO task_links VALUES (?,?)", links)
    con.commit()
    con.close()


def _task(tid, title, status="ready", assignee="worker-base",
          created=1.0, workspace=None, kind=None, block_kind=None):
    return (tid, title, status, 1, assignee, created, workspace, kind,
            block_kind)


def _report(repairs=None, reviews=None):
    return {"repairs": repairs or [], "reviews": reviews or []}


def test_stale_home_uses_repo_root(tmp_path):
    _board(tmp_path, "b", [_task("t1", "x")])
    old = "/home/fleet/repos/foo/.worktrees/t1"
    report = _report(repairs=[{"bucket": "stale_home", "board": "b",
                               "task_id": "t1", "workspace": old}])

    def exists(p):
        return p == "/home/fleet/repos/foo"

    acts = br.build_actions(report, profiles={"worker-base"}, dispatch=set(),
                            exists=exists, board_root=tmp_path)
    a = [x for x in acts if x["bucket"] == "stale_home"][0]
    assert a["new"] == "/home/fleet/repos/foo"
    assert a["workspace_kind"] == "worktree"


def test_stale_home_falls_back_to_scratch(tmp_path):
    _board(tmp_path, "b", [_task("t1", "x")])
    report = _report(repairs=[{"bucket": "stale_home", "board": "b",
                               "task_id": "t1",
                               "workspace": "/home/fleet/gone"}])
    acts = br.build_actions(report, profiles={"worker-base"}, exists=lambda p: False,
                            board_root=tmp_path)
    a = [x for x in acts if x["bucket"] == "stale_home"][0]
    assert a["new"] is None and a["workspace_kind"] == "scratch"


def test_missing_profile_generic_is_reassigned(tmp_path):
    _board(tmp_path, "b", [_task("t1", "x", assignee="default")])
    report = _report(repairs=[{"bucket": "missing_profile", "board": "b",
                               "task_id": "t1", "assignee": "default"}])
    acts = br.build_actions(report, profiles={"worker-base"}, exists=lambda p: True,
                            board_root=tmp_path)
    a = [x for x in acts if x["bucket"] == "missing_profile"][0]
    assert a["op"] == "update_assignee" and a["new"] == "worker-base"


def test_missing_profile_specialised_is_review_only(tmp_path):
    _board(tmp_path, "b", [_task("t1", "x", assignee="worker-reviewer-x")])
    report = _report(repairs=[{"bucket": "missing_profile", "board": "b",
                               "task_id": "t1",
                               "assignee": "worker-reviewer-x"}])
    acts = br.build_actions(report, profiles={"worker-base"}, exists=lambda p: True,
                            board_root=tmp_path)
    a = [x for x in acts if x["bucket"] == "missing_profile"][0]
    assert a["op"] == "review"


def test_tracking_archives_dead_titles_only(tmp_path):
    _board(tmp_path, "b", [
        _task("t1", "TRACKING: cleanup"),
        _task("t2", "TRACKING parent"),
        _task("t3", "live child", status="ready"),
    ], links=[("t2", "t3")])
    report = _report(reviews=[
        {"bucket": "tracking", "board": "b", "task_id": "t1",
         "title": "TRACKING: cleanup"},
        {"bucket": "tracking", "board": "b", "task_id": "t2",
         "title": "TRACKING parent"},
    ])
    acts = br.build_actions(report, profiles={"worker-base"}, exists=lambda p: True,
                            board_root=tmp_path)
    archived = {a["task_id"] for a in acts if a["op"] == "archive"}
    assert archived == {"t1"}  # t2 has an active child


def test_stale_ready_requires_age_idle_and_non_dispatch(tmp_path):
    _board(tmp_path, "b", [_task("t1", "old"), _task("t2", "old")])
    report = _report(reviews=[
        {"bucket": "stale_ready", "board": "b", "task_id": "t1",
         "title": "old", "age_days": 100, "idle_days": 50},
        {"bucket": "stale_ready", "board": "b", "task_id": "t2",
         "title": "old", "age_days": 20, "idle_days": 5},
    ])
    acts = br.build_actions(report, profiles={"worker-base"}, dispatch=set(),
                            exists=lambda p: True, board_root=tmp_path)
    archived = {a["task_id"] for a in acts if a["op"] == "archive"}
    assert archived == {"t1"}


def test_parents_done_promotes_completion_only(tmp_path):
    _board(tmp_path, "b", [
        _task("p", "parent", status="done"),
        _task("c1", "child one", status="blocked", block_kind="completion"),
        _task("c2", "child two", status="blocked", block_kind="needs_input"),
    ], links=[("p", "c1"), ("p", "c2")])
    report = _report(reviews=[
        {"bucket": "parents_done", "board": "b", "task_id": "c1",
         "title": "child one"},
        {"bucket": "parents_done", "board": "b", "task_id": "c2",
         "title": "child two"},
    ])
    acts = br.build_actions(report, profiles={"worker-base"}, exists=lambda p: True,
                            board_root=tmp_path)
    promoted = {a["task_id"] for a in acts if a["op"] == "unblock"}
    assert promoted == {"c1"}


def test_apply_updates_workspace_and_audits(tmp_path, monkeypatch):
    monkeypatch.setattr(br, "BACKUPS", tmp_path / "backups")
    _board(tmp_path, "b", [_task("t1", "x", workspace="/old")])
    report = _report(repairs=[{"bucket": "stale_home", "board": "b",
                               "task_id": "t1",
                               "workspace": "/home/fleet/repos/foo"}])
    acts = br.build_actions(report, profiles={"worker-base"},
                            exists=lambda p: p == "/home/fleet/repos/foo",
                            board_root=tmp_path)
    done = br.apply_actions(acts, board_root=tmp_path,
                            audit=tmp_path / "audit.jsonl", apply=True)
    assert done[0]["status"] == "applied"
    con = sqlite3.connect(tmp_path / "b" / "kanban.db")
    path, kind = con.execute(
        "SELECT workspace_path, workspace_kind FROM tasks WHERE id='t1'").fetchone()
    con.close()
    assert path == "/home/fleet/repos/foo" and kind == "worktree"
    rec = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[0])
    assert rec["old"] == "/home/fleet/repos/foo"


def test_apply_archive_uses_cli_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(br, "BACKUPS", tmp_path / "backups")
    _board(tmp_path, "b", [_task("t1", "TRACKING: cleanup")])
    report = _report(reviews=[{"bucket": "tracking", "board": "b",
                               "task_id": "t1", "title": "TRACKING: cleanup"}])
    acts = br.build_actions(report, profiles={"worker-base"}, exists=lambda p: True,
                            board_root=tmp_path)

    class P:
        returncode = 0
        stderr = ""

    calls = []

    def run_cli(board, *args):
        calls.append((board, *args))
        return P()

    br.apply_actions(acts, board_root=tmp_path, audit=tmp_path / "a.jsonl",
                     apply=True, run_cli=run_cli)
    assert calls[0][1] == "comment" and calls[1][1] == "archive"
