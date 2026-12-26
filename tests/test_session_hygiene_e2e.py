#!/usr/bin/env python3
"""End-to-end test for session-hygiene.sh's reap path (2026-10-07 disk-full).

The bug that filled the disk was silent: two guards skipped the manager forever
and the reap UPDATE raised ``no such column: s.id`` (an UPDATE has no table
alias), so NOTHING was ever reaped and every profile logged ``python failed
rc=1``. These tests run the real script with ``DRY_RUN=0`` and assert the
session is actually closed.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "state" / "manager" / "scripts" / "session-hygiene.sh"

STALE_S = 8 * 86400  # 8 days > the 7-day reap window


def _seed_db(db: Path, *, started_ago: float = STALE_S) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    con.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL, "
        "ended_at REAL, end_reason TEXT, parent_session_id TEXT)")
    con.execute("CREATE TABLE messages (id TEXT, session_id TEXT, timestamp REAL)")
    con.execute(
        "INSERT INTO sessions (id, started_at, ended_at, parent_session_id) "
        "VALUES ('s1', ?, NULL, NULL)", (time.time() - started_ago,))
    con.commit()
    con.close()


def _run(home: Path, profile: str, dry_run: str = "0") -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(home), "DRY_RUN": dry_run,
           "ONLY_PROFILE": profile}
    return subprocess.run(["bash", str(SCRIPT)], env=env,
                          capture_output=True, text=True)


def _ended(db: Path, sid: str = "s1"):
    con = sqlite3.connect(str(db))
    try:
        return con.execute(
            "SELECT ended_at, end_reason FROM sessions WHERE id=?", (sid,)).fetchone()
    finally:
        con.close()


def _write_live_pidfile(profile_dir: Path) -> None:
    # A pid that is certainly alive for the duration of the test.
    profile_dir.joinpath("gateway.pid").write_text(
        '{"pid": %d}' % os.getpid())


def test_manager_is_reaped_even_with_a_live_gateway(tmp_path):
    """The manager's gateway is permanently up — it must still be reaped."""
    home = tmp_path
    db = home / ".hermes" / "profiles" / "manager" / "state.db"
    _seed_db(db)
    _write_live_pidfile(db.parent)

    r = _run(home, "manager")
    assert "python failed" not in (r.stdout + r.stderr), r.stdout + r.stderr
    assert "no such column" not in (r.stdout + r.stderr)
    ended, reason = _ended(db)
    assert ended is not None, "manager stale session was not reaped"
    assert reason == "reaped_stale"


def test_worker_is_reaped_when_gateway_down(tmp_path):
    home = tmp_path
    db = home / ".hermes" / "profiles" / "worker-base" / "state.db"
    _seed_db(db)  # no gateway.pid => down
    r = _run(home, "worker-base")
    assert "python failed" not in (r.stdout + r.stderr), r.stdout + r.stderr
    ended, reason = _ended(db)
    assert ended is not None and reason == "reaped_stale"


def test_dry_run_changes_nothing(tmp_path):
    home = tmp_path
    db = home / ".hermes" / "profiles" / "manager" / "state.db"
    _seed_db(db)
    _write_live_pidfile(db.parent)
    r = _run(home, "manager", dry_run="1")
    assert "python failed" not in (r.stdout + r.stderr)
    ended, _ = _ended(db)
    assert ended is None, "DRY_RUN must not close sessions"


def test_worker_with_live_gateway_is_skipped(tmp_path):
    home = tmp_path
    db = home / ".hermes" / "profiles" / "worker-base" / "state.db"
    _seed_db(db)
    _write_live_pidfile(db.parent)
    _run(home, "worker-base")
    ended, _ = _ended(db)
    assert ended is None, "a live worker gateway must not be reaped"
