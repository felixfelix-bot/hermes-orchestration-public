#!/usr/bin/env python3
"""Unit tests for guarded_reaper policy (§14.5/14.6). Run:
  python3 -m pytest tests/test_guarded_reaper.py -q
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, HERE.parent / "scripts" / "fleet" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


gr = _load("guarded_reaper")
POL = dict(gr.DEFAULT_POLICY, min_size_mb=0, idle_days=14)


def _task(status="blocked", idle_days=30, now=None, **kw):
    t = {"id": "t_x", "status": status, "worker_pid": None, "claim_lock": None,
         "created_at": 1000.0, "started_at": None, "completed_at": None,
         "last_heartbeat_at": None}
    t.update(kw)
    return t


def test_eligible_blocked_idle():
    ok, why = gr.eligible(_task(), POL, 1000.0 + 30 * 86400)
    assert ok, why


def test_eligible_rejects_non_status():
    ok, why = gr.eligible(_task(status="ready"), POL, 1e12)
    assert not ok and "status" in why


def test_eligible_rejects_claimed_and_live_pid():
    assert not gr.eligible(_task(claim_lock="node-a"), POL, 1e12)[0]
    ok, why = gr.eligible(_task(worker_pid=1), POL, 1e12)
    assert not ok and "live-worker" in why


def test_eligible_rejects_recent():
    ok, why = gr.eligible(_task(), POL, 1001.0)
    assert not ok and "idle" in why


def test_collect_artifacts_size_threshold_and_symlink(tmp_path):
    ws = tmp_path / "wt"
    (ws / "target" / "deep").mkdir(parents=True)
    (ws / "target" / "deep" / "blob").write_bytes(b"0" * (2 * 1024 * 1024))
    arts = gr.collect_artifacts(ws, POL, min_mb=1)
    assert len(arts) == 1 and arts[0]["mb"] >= 1
    assert gr.collect_artifacts(ws, POL, min_mb=100) == []
    # a symlinked artifact dir is never followed
    real = tmp_path / "real"
    (real).mkdir()
    (real / "f").write_bytes(b"0" * (2 * 1024 * 1024))
    (ws / "node_modules").symlink_to(real)
    assert all("node_modules" not in a["path"]
               for a in gr.collect_artifacts(ws, POL, min_mb=1))


def _board(tmp_path):
    b = tmp_path / "boards" / "admin"
    b.mkdir(parents=True)
    db = sqlite3.connect(b / "kanban.db")
    db.execute("CREATE TABLE tasks (id TEXT, status TEXT, created_at REAL, "
               "started_at REAL, completed_at REAL, last_heartbeat_at REAL, "
               "worker_pid INTEGER, claim_lock TEXT)")
    return db


def test_scan_links_t_worktree_to_card(tmp_path):
    db = _board(tmp_path)
    db.execute("INSERT INTO tasks VALUES ('t_abc','blocked',1000,NULL,NULL,NULL,NULL,NULL)")
    db.commit(); db.close()
    wt = tmp_path / "worktrees" / "t_abc"
    (wt / "node_modules").mkdir(parents=True)
    (wt / "node_modules" / "blob").write_bytes(b"0" * (2 * 1024 * 1024))

    tasks = gr.load_tasks(tmp_path / "boards")
    items = gr.scan(tmp_path / "worktrees", tasks, POL, 1000.0 + 30 * 86400)
    assert len(items) == 1 and items[0]["task"] == "t_abc"
    assert items[0]["tier"] == "blocked-card"


def test_scan_skips_ready_card_and_orphans_by_default(tmp_path):
    db = _board(tmp_path)
    db.execute("INSERT INTO tasks VALUES ('t_ready','ready',1000,NULL,NULL,NULL,NULL,NULL)")
    db.commit(); db.close()
    wt = tmp_path / "worktrees" / "t_ready"
    (wt / "node_modules").mkdir(parents=True)
    (wt / "node_modules" / "blob").write_bytes(b"0" * (2 * 1024 * 1024))
    # orphan worktree with no card
    orphan = tmp_path / "worktrees" / "mf-consolidate-amp"
    (orphan / "target").mkdir(parents=True)
    (orphan / "target" / "blob").write_bytes(b"0" * (2 * 1024 * 1024))

    tasks = gr.load_tasks(tmp_path / "boards")
    assert gr.scan(tmp_path / "worktrees", tasks, POL, 1e12) == []

    pol = dict(POL, orphan_tier_enabled=True, orphan_idle_days=0)
    items = gr.scan(tmp_path / "worktrees", tasks, pol, 1e12)
    assert len(items) == 1 and items[0]["tier"] == "orphan"


if __name__ == "__main__":
    import sys
    import tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if fn.__code__.co_argcount:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
