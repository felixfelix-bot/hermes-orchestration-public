#!/usr/bin/env python3
"""CRED-H6: a transcript store's mode is a property of the FILE, not its parent.

Measured on CobradorWave during t_8649ad30: 111 transcript stores at mode 0644
totalling 11.62 GB, two of them under 0775 parents and genuinely readable by the
second human account on the box (``sudo -u fleet-admin test -r`` -> rc=0).

The stores were safe only because ``~/.hermes`` happens to be 0700. Any copy that
leaves it for a 0755/0775 destination — an offload dir, a backup dir, /tmp, a
reports tree — is exposed the moment it lands. Parent-dir containment is what
failed, so the fix belongs at creation.

These tests therefore assert the mode under a PERMISSIVE umask, which is the
exact condition the old code relied on the environment to get right.
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import stat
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


health = _load("state_db_health_mode", FLEET / "state_db_health.py")


def _make_db(path: Path, rows: int = 50) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t(x TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(f"row-{i}-{'y' * 80}",) for i in range(rows)])
    conn.commit()
    conn.close()


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _other_readable(path: Path) -> bool:
    """True when a non-owner could open *path* for reading."""
    return bool(path.stat().st_mode & 0o044)


def test_snapshot_db_is_0600_under_permissive_umask(tmp_path):
    """The snapshot must not be world-readable even if the umask says 0000."""
    src = tmp_path / "state.db"
    _make_db(src, rows=50)
    dst = tmp_path / "state.db.snap-1"
    old = os.umask(0o000)
    try:
        health.snapshot_db(src, dst)
    finally:
        os.umask(old)
    assert _mode(dst) == 0o600, (
        f"snapshot landed {_mode(dst):04o} under umask 000; a copy of a transcript "
        "store must be 0600 regardless of the umask")
    assert not _other_readable(dst)


def test_snapshot_db_tightens_a_world_readable_destination(tmp_path):
    """A pre-existing 0644 destination (re-snapshot onto an old name) is tightened."""
    src = tmp_path / "state.db"
    _make_db(src, rows=50)
    dst = tmp_path / "state.db.snap-2"
    dst.write_bytes(b"")
    dst.chmod(0o644)
    health.snapshot_db(src, dst)
    assert _mode(dst) == 0o600


def test_snapshot_db_refuses_a_symlink_destination(tmp_path):
    """A planted symlink must not be followed into a world-readable target."""
    src = tmp_path / "state.db"
    _make_db(src, rows=50)
    victim = tmp_path / "victim"
    victim.write_bytes(b"")
    victim.chmod(0o644)
    link = tmp_path / "state.db.snap-3"
    link.symlink_to(victim)
    try:
        health.snapshot_db(src, link)
    except (OSError, sqlite3.Error):
        pass
    assert _mode(victim) == 0o644, (
        "a symlinked destination must not be written through")


def test_snapshot_db_output_opens_and_holds_the_source_rows(tmp_path):
    """Tightening the mode must not empty or corrupt the copy."""
    src = tmp_path / "state.db"
    _make_db(src, rows=50)
    dst = tmp_path / "state.db.snap-4"
    health.snapshot_db(src, dst)
    conn = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 50
    finally:
        conn.close()


def test_snapshot_db_normalizes_its_wal_and_shm_sidecars(tmp_path):
    """Sidecars SQLite creates beside the snapshot must also be owner-only."""
    src = tmp_path / "state.db"
    _make_db(src, rows=2000)
    dst = tmp_path / "state.db.snap-5"
    old = os.umask(0o000)
    try:
        health.snapshot_db(src, dst)
    finally:
        os.umask(old)
    for suffix in ("-wal", "-shm"):
        p = Path(str(dst) + suffix)
        if p.exists():
            assert _mode(p) == 0o600, f"{p.name} landed {_mode(p):04o}, expected 0600"
