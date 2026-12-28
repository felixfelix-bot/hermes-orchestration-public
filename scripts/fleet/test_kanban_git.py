#!/usr/bin/env python3
"""Tests for kanban_git (ADR-013) — export, claim (no duplicate work), import."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(tmp_home: Path):
    os.environ["HERMES_HOME"] = str(tmp_home)
    spec = importlib.util.spec_from_file_location("kanban_git", HERE / "kanban_git.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _board(boards_root: Path, name: str, rows: list[tuple]):
    d = boards_root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "board.json").write_text(json.dumps({"slug": name}))
    con = sqlite3.connect(str(d / "kanban.db"))
    con.execute("""create table tasks (
        id text primary key, title text, body text, assignee text, status text,
        priority integer, created_by text, created_at text, started_at text,
        completed_at text, workspace_kind text, workspace_path text,
        branch_name text, claim_lock text, claim_expires text, tenant text,
        result text, idempotency_key text, consecutive_failures integer,
        worker_pid integer, last_failure_error text, max_runtime_seconds integer,
        last_heartbeat_at text, current_run_id text, workflow_template_id text,
        current_step_key text, skills text, model_override text, max_retries integer)
    """)
    for r in rows:
        con.execute("insert into tasks (id,title,status,assignee) values (?,?,?,?)", r)
    con.commit()
    con.close()


def test_export_and_claim(tmp_path):
    kg = _load(tmp_path / "home")
    broot = tmp_path / "boards"
    repo = tmp_path / "kanban-repo"
    repo.mkdir(parents=True, exist_ok=True)
    _board(broot, "alpha", [("t1", "first", "todo", "worker")])

    n = kg.export(repo, broot)
    assert n >= 1
    f = repo / "boards" / "alpha" / "tasks" / "t1.json"
    assert f.exists()
    rec = json.loads(f.read_text())
    assert rec["id"] == "t1" and rec["_board"] == "alpha"
    assert (repo / "boards" / "alpha" / "index.json").exists()

    # claim: first node wins, second loses, holder re-claims
    assert kg.claim(repo, "alpha", "t1", "nodeA", ttl=3600) is True
    assert kg.claim(repo, "alpha", "t1", "nodeB", ttl=3600) is False
    assert kg.claim(repo, "alpha", "t1", "nodeA", ttl=3600) is True


def test_expired_claim_allows_takeover(tmp_path):
    kg = _load(tmp_path / "home2")
    repo = tmp_path / "repo2"
    repo.mkdir(parents=True, exist_ok=True)
    cdir = repo / "claims"
    cdir.mkdir()
    (cdir / "alpha__t9.json").write_text(json.dumps(
        {"key": "alpha__t9", "node": "nodeA", "expires": int(time.time()) - 10}))
    assert kg.claim(repo, "alpha", "t9", "nodeB", ttl=60) is True


def test_import_forward_only_and_dry_run(tmp_path):
    kg = _load(tmp_path / "home3")
    broot = tmp_path / "boards3"
    repo = tmp_path / "repo3"
    repo.mkdir(parents=True, exist_ok=True)
    _board(broot, "beta", [("b1", "x", "todo", "w")])
    kg.export(repo, broot)

    # change file status todo -> done
    f = repo / "boards" / "beta" / "tasks" / "b1.json"
    rec = json.loads(f.read_text())
    rec["status"] = "done"
    f.write_text(json.dumps(rec))

    # dry-run: reports 1 change, DB unchanged
    assert kg.import_status(repo, broot, apply=False) == 1
    con = sqlite3.connect(str(broot / "beta" / "kanban.db"))
    assert con.execute("select status from tasks where id='b1'").fetchone()[0] == "todo"
    con.close()

    # apply: DB updated
    assert kg.import_status(repo, broot, apply=True) == 1
    con = sqlite3.connect(str(broot / "beta" / "kanban.db"))
    assert con.execute("select status from tasks where id='b1'").fetchone()[0] == "done"
    con.close()

    # backward transition (done -> todo) is refused
    rec["status"] = "todo"
    f.write_text(json.dumps(rec))
    assert kg.import_status(repo, broot, apply=True) == 0


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        test_export_and_claim(p / "a")
        test_expired_claim_allows_takeover(p / "b")
        test_import_forward_only_and_dry_run(p / "c")
    print("ALL PASS")
