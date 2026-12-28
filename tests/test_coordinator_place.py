"""Tests for the lease -> remote work placer."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import coordinator_place as cp  # noqa: E402


def _task(**over):
    task = {"id": "t1", "title": "Write docs", "body": "Explain it.",
            "priority": 1, "urgency": "soon", "assignee": "worker-routing",
            "workspace_path": "/home/x/repos/r", "model_override": None,
            "created_at": 1}
    task.update(over)
    return task


def test_build_item_answer_only_and_chain(monkeypatch):
    monkeypatch.setattr(cp, "_class_of", lambda b, t: "docs")
    item = cp.build_item(
        "b", _task(),
        {"id": "lease-1", "chain_id": "b/t1", "task_ids": ["t1", "t2"]},
        {"model": "m", "self": "node-a", "max_runtime_s": 10}, "repo")
    assert item["answer_only"] is True
    assert item["profile"] == "worker-routing"
    assert item["chain_root"] == "t1"
    assert set(item["chain_tasks"]) == {"t1", "t2"}
    assert item["owner"] == "node-a"


def test_build_item_coding_is_not_answer_only(monkeypatch):
    monkeypatch.setattr(cp, "_class_of", lambda b, t: "coding")
    item = cp.build_item("b", _task(), {"id": "l", "task_ids": ["t1"]},
                         {"model": "", "self": "node-a"}, "")
    assert item["answer_only"] is False
    assert item["profile"] == "worker-routing"


def _patch_writeback(monkeypatch, calls, status="blocked"):
    monkeypatch.setattr(cp, "task_status", lambda b, t: status)
    monkeypatch.setattr(cp, "_unblock", lambda b, t, r="": calls.append(("unblock", b, t)))
    monkeypatch.setattr(cp, "_comment", lambda b, t, text: calls.append(("comment", b, t, text)))
    monkeypatch.setattr(cp, "_complete", lambda b, t, s: calls.append(("complete", b, t, s)))
    monkeypatch.setattr(cp, "_cli", lambda b, *a, **k: calls.append(("cli", b, *a)))


def test_writeback_success_unblocks_comments_completes(monkeypatch):
    calls = []
    _patch_writeback(monkeypatch, calls)
    action = cp._writeback({"board": "b", "task_id": "t1", "rc": 0,
                            "summary": "did it", "node": "node-g",
                            "lease_id": "l1"}, cp.DEFAULTS)
    assert action == "done"
    assert [c[0] for c in calls] == ["unblock", "comment", "complete"]


def test_writeback_failure_retries_then_blocks(monkeypatch):
    calls = []
    _patch_writeback(monkeypatch, calls)
    first = cp._writeback({"board": "b", "task_id": "t1", "rc": 1,
                           "summary": "boom", "attempts": 1,
                           "lease_id": "l1"}, cp.DEFAULTS)
    assert first == "ready-retry"
    calls.clear()
    second = cp._writeback({"board": "b", "task_id": "t1", "rc": 1,
                            "summary": "boom", "attempts": 2,
                            "lease_id": "l1"}, cp.DEFAULTS)
    assert second == "blocked-failed"
    assert calls[-1][0] == "cli" and "block" in calls[-1]


def test_writeback_skips_done_card(monkeypatch):
    calls = []
    _patch_writeback(monkeypatch, calls, status="done")
    assert cp._writeback({"board": "b", "task_id": "t1", "rc": 0},
                         cp.DEFAULTS) == "skipped-done"
    assert calls == []


def test_place_remote_blocks_and_pushes(monkeypatch):
    state = {}
    pushed, claimed = [], []
    monkeypatch.setattr(cp, "top_ready", lambda b: _task())
    monkeypatch.setattr(cp, "_class_of", lambda b, t: "coding")
    monkeypatch.setattr(cp, "_post", lambda s, p, payload, timeout=10.0: {
        "decision": "lease",
        "lease": {"id": "lease-1", "node": "node-g", "chain_id": "b/t1",
                  "task_ids": ["t1"]}})
    monkeypatch.setattr(cp, "_push", lambda host, item: pushed.append((host, item)) or True)
    monkeypatch.setattr(cp, "_claim", lambda b, t, ttl: claimed.append((b, t, ttl)))
    monkeypatch.setattr(cp, "_profiles_on", lambda h, s, c, n, force=False: {"worker-routing"})
    cfg = dict(cp.DEFAULTS, self="node-a")
    out = cp._place(state, cfg, boards=["b"])
    assert out[0]["action"] == "leased"
    assert pushed[0][0] == "node-g" and pushed[0][1]["task_id"] == "t1"
    assert claimed[0][1] == "t1"
    assert state["b/t1"]["status"] == "leased"


def test_place_local_releases_lease(monkeypatch):
    state = {}
    monkeypatch.setattr(cp, "_dispatch_local", lambda b: True)
    released = []
    monkeypatch.setattr(cp, "top_ready", lambda b: _task())
    monkeypatch.setattr(cp, "_class_of", lambda b, t: "docs")
    monkeypatch.setattr(cp, "_post", lambda s, p, payload, timeout=10.0: (
        released.append(p) if p.endswith("/release") else
        {"decision": "lease",
         "lease": {"id": "lease-1", "node": "node-a", "task_ids": ["t1"]}}))
    cfg = dict(cp.DEFAULTS, self="node-a")
    out = cp._place(state, cfg, boards=["b"])
    assert out[0]["action"] == "local"
    assert released and released[0].endswith("/release")
    assert state["b/t1"]["status"] == "local"


def test_place_skips_node_missing_profile(monkeypatch):
    state = {}
    monkeypatch.setattr(cp, "_dispatch_local", lambda b: True)
    monkeypatch.setattr(cp, "top_ready", lambda b: _task(assignee="worker-special"))
    monkeypatch.setattr(cp, "_class_of", lambda b, t: "coding")
    monkeypatch.setattr(cp, "_post", lambda s, p, payload, timeout=10.0: {
        "decision": "lease",
        "lease": {"id": "lease-1", "node": "node-g", "task_ids": ["t1"]}})
    monkeypatch.setattr(cp, "_profiles_on", lambda h, s, c, n, force=False: {"worker-base"})
    out = cp._place(state, dict(cp.DEFAULTS, self="node-a"), boards=["b"])
    assert out[0]["action"] == "local-no-profile"
    assert state["b/t1"]["status"] == "local"


def test_collect_applies_and_cleans(monkeypatch):
    state = {"b/t1": {"status": "leased", "lease_id": "l1", "attempts": 1}}
    cleaned, released = [], []
    monkeypatch.setattr(cp, "_remote_done", lambda h: [{
        "lease_id": "l1", "board": "b", "task_id": "t1", "rc": 0,
        "summary": "ok", "node": "node-g"}])
    monkeypatch.setattr(cp, "_writeback", lambda item, cfg, dry_run=False: "done")
    monkeypatch.setattr(cp, "_remote_cleanup", lambda h, l: cleaned.append((h, l)))
    monkeypatch.setattr(cp, "_post", lambda s, p, payload, timeout=10.0: (
        released.append(p) or {}))
    cfg = dict(cp.DEFAULTS, executors=["node-g"])
    out = cp._collect(state, cfg)
    assert out[0]["action"] == "done"
    assert cleaned == [("node-g", "l1")]
    assert state == {}


def test_reconcile_stale_unblocks(monkeypatch):
    state = {"b/t1": {"status": "leased", "lease_id": "l1", "node": "node-g",
                      "board": "b", "task_id": "t1", "ts": 0}}
    unblocked, released = [], []
    monkeypatch.setattr(cp, "task_status", lambda b, t: "blocked")
    monkeypatch.setattr(cp, "_unblock", lambda b, t, r="": unblocked.append((b, t)))
    monkeypatch.setattr(cp, "_post", lambda s, p, payload, timeout=10.0: (
        released.append(p) or {}))
    cfg = dict(cp.DEFAULTS, max_runtime_s=10)
    out = cp._reconcile_stale(state, cfg, now=1000)
    assert out[0]["action"] == "expired"
    assert unblocked == [("b", "t1")]
    assert state == {}


def test_top_ready_tolerates_schema_drift(tmp_path):
    """New boards omit `urgency`; the placer must not silently skip them."""
    import sqlite3
    d = tmp_path / "boards" / "new"
    d.mkdir(parents=True)
    con = sqlite3.connect(d / "kanban.db")
    con.execute("""CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT,
        body TEXT, status TEXT, priority INTEGER, assignee TEXT,
        created_at REAL)""")
    con.execute("INSERT INTO tasks VALUES ('t1','T','B','ready',1,'worker-base',1)")
    con.commit(); con.close()
    row = cp.top_ready("new", board_root=tmp_path / "boards")
    assert row and row["id"] == "t1"


def test_place_skips_coding_without_repo_and_persists(monkeypatch, tmp_path):
    state = {}
    monkeypatch.setattr(cp, "_dispatch_local", lambda b: True)
    monkeypatch.setattr(cp, "top_ready", lambda b: _task(workspace_path=None))
    monkeypatch.setattr(cp, "_class_of", lambda b, t: "coding")
    cfg = dict(cp.DEFAULTS, self="node-a")
    out = cp._place(state, cfg, boards=["b"],
                    state_path=tmp_path / "state.json")
    assert out[0]["action"] == "local-no-repo"
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["b/t1"]["why"] == "no-repo"


def test_infer_repo_prefers_workspace_over_board_map():
    task = {"workspace_path": "/home/x/repos/cvm-registry/.worktrees/t1"}
    assert cp._infer_repo("contextvm-services", task,
                          {"contextvm-services": "contextvm-services"}) == "cvm-registry"
    # no workspace -> board fallback
    assert cp._infer_repo("b", {"workspace_path": ""}, {"b": "mapped"}) == "mapped"
    # repo root (no worktree)
    assert cp._infer_repo("b", {"workspace_path": "/home/x/repos/cvm-orders"},
                          {"b": "mapped"}) == "cvm-orders"


def test_reconcile_orphans_clears_missing_lease(monkeypatch, tmp_path):
    state = {"b/t1": {"status": "leased", "lease_id": "l1", "board": "b",
                      "task_id": "t1", "node": "node-g"}}
    monkeypatch.setattr(cp, "_get", lambda s, p: {"now": 1,
                                                  "leases": [{"id": "l2"}]})
    monkeypatch.setattr(cp, "task_status", lambda b, t: "blocked")
    monkeypatch.setattr(cp, "_blocked_by_lease", lambda b, t, l: True)
    unblocked, cleaned = [], []
    monkeypatch.setattr(cp, "_unblock", lambda b, t, r="": unblocked.append((b, t)))
    monkeypatch.setattr(cp, "_remote_cleanup", lambda h, l: cleaned.append((h, l)))
    out = cp._reconcile_orphans(state, cp.DEFAULTS,
                                state_path=tmp_path / "s.json")
    assert out[0]["action"] == "orphan-cleared"
    assert state == {}
    assert unblocked == [("b", "t1")] and cleaned == [("node-g", "l1")]


def test_reconcile_orphans_keeps_active_lease(monkeypatch):
    state = {"b/t1": {"status": "leased", "lease_id": "l1", "board": "b",
                      "task_id": "t1", "node": "node-g"}}
    monkeypatch.setattr(cp, "_get", lambda s, p: {"now": 1,
                                                  "leases": [{"id": "l1"}]})
    out = cp._reconcile_orphans(state, cp.DEFAULTS)
    assert out == [] and "b/t1" in state


def test_place_skips_local_only_board(monkeypatch):
    state = {}
    called = []
    monkeypatch.setattr(cp, "top_ready", lambda b: called.append(b) or _task())
    cfg = dict(cp.DEFAULTS, self="node-a", local_only_boards=["admin"])
    out = cp._place(state, cfg, boards=["admin"])
    assert out[0]["action"] == "local-board"
    assert called == []


def test_build_item_maps_broken_model(monkeypatch):
    monkeypatch.setattr(cp, "_class_of", lambda b, t: "coding")
    item = cp.build_item(
        "b", _task(model_override="gpt-5.5"),
        {"id": "l", "task_ids": ["t1"]},
        {"model": "deepseek/deepseek-flash", "self": "node-a",
         "model_map": {"gpt-5.5": "deepseek/deepseek-flash"}}, "repo")
    assert item["model"] == "deepseek/deepseek-flash"


def test_release_to_ready_closes_run_without_reclaim(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setattr(cp, "KANBAN", tmp_path)
    d = tmp_path / "b"
    d.mkdir()
    con = sqlite3.connect(d / "kanban.db")
    con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, "
                "claim_lock TEXT, claim_expires REAL, current_run_id INTEGER, "
                "worker_pid INTEGER)")
    con.execute("INSERT INTO tasks VALUES ('t1','running','host:1',999,7,NULL)")
    con.execute("CREATE TABLE task_runs (id INTEGER PRIMARY KEY, task_id TEXT, "
                "status TEXT, outcome TEXT, ended_at REAL)")
    con.execute("INSERT INTO task_runs(task_id,status,outcome) VALUES ('t1','running',NULL)")
    con.commit(); con.close()
    assert cp._release_to_ready("b", "t1", "test")
    con = sqlite3.connect(d / "kanban.db")
    st, lock = con.execute("SELECT status,claim_lock FROM tasks WHERE id='t1'").fetchone()
    run = con.execute("SELECT status,outcome FROM task_runs WHERE task_id='t1'").fetchone()
    con.close()
    assert st == "ready" and lock is None
    assert run == ("done", "remote_retry")


def test_writeback_session_limit_does_not_complete(monkeypatch):
    calls = []
    _patch_writeback(monkeypatch, calls)
    action = cp._writeback({
        "board": "b", "task_id": "t1", "rc": 0,
        "summary": "Hermes is at the active session limit (1/1). Held by: cli",
        "node": "node-e", "lease_id": "l1",
    }, cp.DEFAULTS)
    assert action == "blocked-failed"
    names = [c[0] for c in calls]
    assert "complete" not in names
    assert calls[-1][0] == "cli" and "block" in calls[-1]
