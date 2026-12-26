#!/usr/bin/env python3
"""Tests for the state.db snapshot + retention job."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_load("state_db_health", FLEET / "state_db_health.py")
snap = _load("state_db_snapshot", FLEET / "state_db_snapshot.py")


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t(x)")
    conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(20)])
    conn.commit()
    conn.close()


def test_select_for_deletion_keeps_recent_and_daily():
    d = 86400
    a, b, c, e, f = (Path(x) for x in "abcef")
    snaps = [
        (a, 10 * d + 100),  # day 10
        (b, 10 * d + 200),  # day 10 (newer)
        (c, 9 * d + 100),   # day 9
        (e, 8 * d + 100),   # day 8
        (f, 1 * d + 100),   # day 1
    ]
    deleted = set(snap.select_for_deletion(snaps, keep_recent=2, daily_keep=2))
    # newest 2 = {b, a}; newest-per-day for last 2 days = {b, c}
    assert deleted == {e, f}


def test_select_for_deletion_empty():
    assert snap.select_for_deletion([], 5, 5) == []


def test_snapshot_one_writes_a_valid_copy(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    res = snap.snapshot_one(db)
    assert res["ok"], res
    snapfile = tmp_path / res["snap"]
    assert snapfile.is_file()
    conn = sqlite3.connect(str(snapfile))
    assert conn.execute("PRAGMA quick_check;").fetchone()[0] == "ok"
    conn.close()


def test_has_snapshot_today(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    assert snap.has_snapshot_today(db) is False
    (tmp_path / "state.db.snap-123").write_bytes(b"x")  # fresh mtime = today
    assert snap.has_snapshot_today(db) is True


def test_snapshot_one_rejects_empty(tmp_path):
    db = tmp_path / "state.db"
    db.write_bytes(b"")
    assert snap.snapshot_one(db)["ok"] is False


def test_prune_removes_old_snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(snap, "KEEP_RECENT", 1)
    monkeypatch.setattr(snap, "DAILY_KEEP", 0)
    old = tmp_path / "state.db.snap-1"
    new = tmp_path / "state.db.snap-2"
    old.write_bytes(b"x")
    new.write_bytes(b"y")
    import os
    os.utime(old, (1000, 1000))
    os.utime(new, (2000, 2000))
    removed = snap.prune(tmp_path, keep_recent=1, daily_keep=0)
    assert removed == ["state.db.snap-1"]
    assert new.exists() and not old.exists()


def test_run_skips_database_larger_than_the_per_file_cap(tmp_path, monkeypatch):
    """2026-11-03: the 3.3 GB manager DB produced a 3.1 GB snapshot every run.

    The corpus byte budget could never bound it because the newest snapshot is
    always kept, so the cap has to apply to the individual copy too.
    """
    db = tmp_path / "state.db"
    _make_db(db)
    assert db.stat().st_size > 100
    monkeypatch.setattr(snap, "MAX_SNAP_BYTES", 100)
    monkeypatch.setattr(snap, "MIN_FREE_GB", 0.0)
    monkeypatch.setattr(snap, "HERMES", tmp_path)
    monkeypatch.setattr(snap, "BOT", tmp_path / "bot")
    monkeypatch.setattr(snap, "RESULT", tmp_path / "bot" / "state_db_snapshot.json")
    monkeypatch.setattr(
        snap, "find_state_dbs", lambda profile, exclude=None: [("manager", db)]
    )
    out = snap.run(profile="manager")
    assert out["snapshots"][0]["skipped"] == "too_large"
    assert out["snapshots"][0]["ok"] is True
    assert not list(tmp_path.glob("state.db.snap-*"))
