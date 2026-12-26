#!/usr/bin/env python3
"""Tests for bulk-serial.sh's skip ledger (P0 of the bulk-lock pile-up fix).

Root cause (2026-10-10): every `*.service.d/20-bulk-serial.conf` carried
`SuccessExitStatus=1`, and `flock -w N` exits 1 on timeout — so a *skip* was
recorded as unit SUCCESS (`Result=success`, `ExecMainStatus=1`) and 134 of 527
daily bulk runs were silently discarded with zero journal failures.

The wrapper must therefore:
  * distinguish a lock TIMEOUT from a cmd failure,
  * record the timeout as an EXPECTED, OBSERVABLE skip
    (`SKIPPED bulk job=<name>` in the log + `<job>.count` / `<job>.attempts`),
  * exit 0 on a skip (so `ExecMainStatus=1` count goes to 0), and
  * propagate the wrapped command's own status on a real failure.

These run the real script against a real flock(2) lock (held in-process via
fcntl, so there is no start-up race), not a mock.
"""
from __future__ import annotations

import fcntl
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "fleet" / "bulk-serial.sh"


@contextmanager
def _held(fd: int):
    """Hold an exclusive flock(2) on ``fd`` for the duration (same syscall flock(1) uses)."""
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _run(tmp_path: Path, cmd: list[str], *, wait: str = "1"):
    lock = tmp_path / "hermes-test.lock"
    skip_log = tmp_path / "skips.log"
    skip_state = tmp_path / "state"
    env = dict(os.environ)
    env.update(
        BULK_LOCK_NAME=lock.name,
        BULK_LOCK_WAIT=wait,
        BULK_JOB_NAME="testjob",
        BULK_SKIP_LOG=str(skip_log),
        BULK_SKIP_STATE=str(skip_state),
        XDG_RUNTIME_DIR=str(tmp_path),
        HOME=str(tmp_path),
    )
    proc = subprocess.run(
        ["bash", str(WRAPPER), *cmd], env=env, capture_output=True, text=True
    )
    return proc, skip_log, skip_state, lock


def _count(state: Path, job: str, kind: str) -> int:
    f = state / f"{job}.{kind}"
    return int(f.read_text().strip()) if f.exists() else 0


def test_skip_on_lock_timeout_is_logged_and_counted(tmp_path):
    fd = os.open(tmp_path / "hermes-test.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        with _held(fd):
            proc, skip_log, state, _ = _run(tmp_path, ["/bin/echo", "should-not-run"])
    finally:
        os.close(fd)
    assert proc.returncode == 0, proc
    assert "should-not-run" not in proc.stdout          # the job never ran
    log = skip_log.read_text()
    assert "SKIPPED bulk job=testjob" in log
    assert "reason=lock-timeout" in log
    assert "SKIPPED bulk job=testjob" in proc.stderr     # also visible in the journal
    assert _count(state, "testjob", "count") == 1        # the card's <job>.count
    assert _count(state, "testjob", "attempts") == 1


def test_skip_counter_increments_per_attempt(tmp_path):
    fd = os.open(tmp_path / "hermes-test.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        with _held(fd):
            for _ in range(3):
                proc, _, state, _ = _run(tmp_path, ["/bin/echo", "x"])
                assert proc.returncode == 0
    finally:
        os.close(fd)
    assert _count(state, "testjob", "count") == 3
    assert _count(state, "testjob", "attempts") == 3


def test_successful_run_executes_and_records_no_skip(tmp_path):
    proc, skip_log, state, _ = _run(tmp_path, ["/bin/echo", "ran-fine"])
    assert proc.returncode == 0
    assert "ran-fine" in proc.stdout
    assert not (skip_log.exists() and "SKIPPED" in skip_log.read_text())
    assert _count(state, "testjob", "count") == 0
    assert _count(state, "testjob", "attempts") == 1


def test_command_failure_propagates_and_is_not_a_skip(tmp_path):
    proc, skip_log, state, _ = _run(tmp_path, ["/bin/sh", "-c", "exit 3"])
    assert proc.returncode == 3
    assert not (skip_log.exists() and "SKIPPED" in skip_log.read_text())
    assert _count(state, "testjob", "count") == 0
    assert _count(state, "testjob", "attempts") == 1


def test_zero_wait_is_try_once(tmp_path):
    """kanban-git-sync uses BULK_LOCK_WAIT=0 — must still record a skip."""
    fd = os.open(tmp_path / "hermes-test.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        with _held(fd):
            proc, skip_log, state, _ = _run(tmp_path, ["/bin/echo", "x"], wait="0")
    finally:
        os.close(fd)
    assert proc.returncode == 0
    assert "reason=lock-timeout" in skip_log.read_text()
    assert _count(state, "testjob", "count") == 1


def test_sharded_lock_name_isolates_classes(tmp_path):
    """A holder on BULK_LOCK_NAME=hermes-bulk-git.lock must not skip a -serve job."""
    git_lock = tmp_path / "hermes-bulk-git.lock"
    fd = os.open(git_lock, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        with _held(fd):
            lock = tmp_path / "hermes-bulk-serve.lock"
            env = dict(os.environ)
            env.update(
                BULK_LOCK_NAME=lock.name, BULK_LOCK_WAIT="1",
                BULK_JOB_NAME="servejob", HOME=str(tmp_path),
                XDG_RUNTIME_DIR=str(tmp_path),
                BULK_SKIP_LOG=str(tmp_path / "skips.log"),
                BULK_SKIP_STATE=str(tmp_path / "state"),
            )
            proc = subprocess.run(
                ["bash", str(WRAPPER), "/bin/echo", "serve-ran"],
                env=env, capture_output=True, text=True,
            )
    finally:
        os.close(fd)
    assert proc.returncode == 0
    assert "serve-ran" in proc.stdout


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        for name, fn in sorted(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn(p)
                print("ok", name)
    print("PASS bulk-serial")
