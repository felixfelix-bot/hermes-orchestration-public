#!/usr/bin/env python3
"""Idle-profile snapshot policy (BUG 2, 2026-10-10).

Each worker profile directory used to get exactly ONE snapshot per run, and
because the copy is always taken *after* the profile stopped being written, that
copy was always the newest — so no retained-N setting could ever free it, and the
only reclaim path was deleting the profile's sole restore point. Measured that
day: 10 worker profiles, 1921 MB, all re-copied in a single run 12.3 h after the
profiles were last written (they were idle the whole time).

Policy: a profile that has not been written since its newest snapshot is not
re-copied (the copy is already current) and its surplus duplicates collapse to
one restore point. Anything we cannot prove idle is snapshotted as before.
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import time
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

HOUR = 3600.0


def _db(path: Path, rows: int = 5) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t(x)")
    conn.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
    conn.commit()
    conn.close()


def _touch(path: Path, age_s: float) -> None:
    ts = time.time() - age_s
    os.utime(path, (ts, ts))


def _names(d: Path) -> list:
    return sorted(p.name for p, _ in snap.list_snaps(d))


def _mk_snap(d: Path, name: str, age_s: float) -> Path:
    p = d / name
    p.write_bytes(b"snap")
    _touch(p, age_s)
    return p


# --- is_idle: the fail-safe direction matters more than the happy path --------

def test_no_snapshot_is_never_idle(tmp_path):
    db = tmp_path / "state.db"
    _db(db)
    assert snap.is_idle(db, None) is False


def test_unwritten_since_the_snapshot_is_idle(tmp_path):
    db = tmp_path / "state.db"
    _db(db)
    _touch(db, 12 * HOUR)
    s = _mk_snap(tmp_path, "state.db.snap-1", 1 * HOUR)
    assert snap.is_idle(db, s) is True


def test_written_after_the_snapshot_is_not_idle(tmp_path):
    db = tmp_path / "state.db"
    _db(db)
    _touch(db, 1 * HOUR)
    s = _mk_snap(tmp_path, "state.db.snap-1", 12 * HOUR)
    assert snap.is_idle(db, s) is False


def test_wal_write_after_the_snapshot_is_not_idle(tmp_path):
    """WAL mode: writes land in state.db-wal, the main file's mtime can stay put.

    Reading only state.db here would silently stop backing up a live profile.
    """
    db = tmp_path / "state.db"
    _db(db)
    _touch(db, 12 * HOUR)
    wal = tmp_path / "state.db-wal"
    wal.write_bytes(b"w")
    _touch(wal, 0.5 * HOUR)
    s = _mk_snap(tmp_path, "state.db.snap-1", 1 * HOUR)
    assert snap.last_write_mtime(db) > s.stat().st_mtime
    assert snap.is_idle(db, s) is False


def test_missing_snapshot_file_is_not_idle(tmp_path):
    db = tmp_path / "state.db"
    _db(db)
    _touch(db, 12 * HOUR)
    gone = tmp_path / "state.db.snap-gone"
    assert snap.is_idle(db, gone) is False


# --- surplus collapse --------------------------------------------------------

def test_select_idle_surplus_keeps_only_the_newest(tmp_path):
    snaps = [(_mk_snap(tmp_path, f"state.db.snap-{i}", i * HOUR), 0) for i in range(3)]
    snaps = [(p, p.stat().st_mtime) for p, _ in snaps]
    surplus = snap.select_idle_surplus(snaps)
    newest = max(snaps, key=lambda x: x[1])[0]
    assert newest not in surplus
    assert set(surplus) == {p for p, _ in snaps} - {newest}


def test_prune_idle_collapses_to_one_restore_point(tmp_path):
    db = tmp_path / "state.db"
    _db(db)
    _mk_snap(tmp_path, "state.db.snap-1", 3 * HOUR)
    _mk_snap(tmp_path, "state.db.snap-2", 2 * HOUR)
    newest = _mk_snap(tmp_path, "state.db.snap-3", 1 * HOUR)
    removed = snap.prune_idle(tmp_path)
    assert sorted(removed) == ["state.db.snap-1", "state.db.snap-2"]
    assert newest.exists()
    assert len(_names(tmp_path)) == 1


def test_prune_idle_removes_sidecars(tmp_path):
    _mk_snap(tmp_path, "state.db.snap-1", 3 * HOUR)
    _mk_snap(tmp_path, "state.db.snap-2", 1 * HOUR)
    (tmp_path / "state.db.snap-1-wal").write_bytes(b"w")
    (tmp_path / "state.db.snap-1-shm").write_bytes(b"s")
    snap.prune_idle(tmp_path)
    assert not (tmp_path / "state.db.snap-1-wal").exists()
    assert not (tmp_path / "state.db.snap-1-shm").exists()


# --- run() end-to-end: no new copy for an idle profile -----------------------

def _run_on(tmp_path, monkeypatch, name: str, db: Path):
    monkeypatch.setattr(snap, "BOT", tmp_path / "bot")
    monkeypatch.setattr(snap, "STAGGER_S", 0.0)
    monkeypatch.setattr(snap, "SKIP_IDLE", True)
    monkeypatch.setattr(snap, "free_gb", lambda p: 999.0)
    monkeypatch.setattr(snap, "_targets", lambda profile: [(name, db)])
    return snap.run(None)


def test_run_does_not_recopy_an_idle_profile(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _db(db)
    _touch(db, 12 * HOUR)
    _mk_snap(tmp_path, "state.db.snap-1", 1 * HOUR)
    before = _names(tmp_path)

    out = _run_on(tmp_path, monkeypatch, "worker-reviewer-x", db)

    res = out["snapshots"][0]
    assert res["skipped"] == "idle", res
    assert _names(tmp_path) == before, "an idle profile gained or lost a restore point"


def test_run_collapses_duplicates_of_an_idle_profile(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _db(db)
    _touch(db, 12 * HOUR)
    _mk_snap(tmp_path, "state.db.snap-1", 3 * HOUR)
    newest = _mk_snap(tmp_path, "state.db.snap-2", 1 * HOUR)

    out = _run_on(tmp_path, monkeypatch, "worker-reviewer-x", db)

    res = out["snapshots"][0]
    assert res["skipped"] == "idle", res
    assert res["removed"] == ["state.db.snap-1"], res
    assert _names(tmp_path) == [newest.name]


def test_run_still_snapshots_an_active_profile(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _db(db)
    _touch(db, 1 * HOUR)  # written after the snapshot -> active
    _mk_snap(tmp_path, "state.db.snap-1", 12 * HOUR)

    out = _run_on(tmp_path, monkeypatch, "worker-base", db)

    res = out["snapshots"][0]
    assert res.get("ok") and res.get("snap"), res
    assert "skipped" not in res, res
    assert len(_names(tmp_path)) == 2


def test_skip_idle_can_be_disabled(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    _db(db)
    _touch(db, 12 * HOUR)
    _mk_snap(tmp_path, "state.db.snap-1", 1 * HOUR)
    monkeypatch.setattr(snap, "BOT", tmp_path / "bot")
    monkeypatch.setattr(snap, "STAGGER_S", 0.0)
    monkeypatch.setattr(snap, "SKIP_IDLE", False)
    monkeypatch.setattr(snap, "free_gb", lambda p: 999.0)
    monkeypatch.setattr(snap, "_targets", lambda profile: [("manager", db)])
    out = snap.run(None)
    assert out["snapshots"][0].get("snap"), "SKIP_IDLE=False must snapshot anyway"


if __name__ == "__main__":
    import subprocess
    raise SystemExit(subprocess.call(["python3", "-m", "pytest", "-q", __file__]))
