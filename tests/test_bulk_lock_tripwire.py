"""Tests for bulk_lock_tripwire.py (bulk-serial lock watchdog).

Covers the parse layer (holder vs waiter disambiguation from lslocks), the P1
"the alert must name the holder" fix, the P0 skip-ledger read, and the CLI
self-test. `unit_for_pid` reads /proc and is exercised live by the cron.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

BLT = (Path(__file__).resolve().parent.parent
       / "scripts" / "fleet" / "bulk_lock_tripwire.py")
_spec = importlib.util.spec_from_file_location("bulk_lock_tripwire_test", BLT)
blt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(blt)

FIXTURE = (
    "COMMAND             PID  TYPE  SIZE MODE   M     START      END PATH\n"
    "flock           1291799 FLOCK      WRITE* 0         0        0 "
    "/run/user/1001/hermes-bulk.lock\n"
    "flock           1290505 FLOCK      WRITE* 0         0        0 "
    "/run/user/1001/hermes-bulk.lock\n"
    "flock              2782 FLOCK      WRITE  0         0        0 "
    "/run/user/1001/hermes-bulk.lock\n"
    "flock           9999999 FLOCK      WRITE* 0         0        0 "
    "/run/user/9999/other.lock\n"
)


def test_self_test_passes():
    assert blt.main(["--self-test"]) == 0


def test_holder_vs_waiter_split():
    holders, waiters = blt.parse_holders(FIXTURE)
    assert holders == [2782]           # no trailing '*'
    assert waiters == 2                # two 'WRITE*' waiters on this lock


def test_waiter_pids_matches_count():
    pids = blt.waiter_pids(FIXTURE)
    assert pids == [1291799, 1290505]
    assert len(pids) == 2


# ── P1: the alert must be self-explaining ────────────────────────────────────

def test_holder_threshold_lowered_to_180():
    # 587 s held starved every -w 120 peer while a 600 s threshold stayed silent.
    assert blt.DEFAULT_THRESHOLD == 180


def test_waiter_problem_always_names_holders():
    msg = blt.waiter_problem(
        28, "collector; exporter", ["holder pid 1 unit=x.service elapsed=9m47s"],
        waiter_threshold=25)
    assert "28 jobs are queued" in msg
    assert "unit=x.service" in msg
    assert "elapsed=9m47s" in msg


def test_waiter_problem_without_holder_is_explicit():
    msg = blt.waiter_problem(28, "collector", [], waiter_threshold=25)
    assert "none visible" in msg       # never silently omit the cause section


def test_holder_lines_reports_this_process():
    """Takes an lslocks fixture shaped like the real one, with our own pid as holder."""
    pid = os.getpid()
    text = ("COMMAND PID TYPE SIZE MODE M START END PATH\n"
            f"flock {pid} FLOCK WRITE 0 0 0 /run/user/1001/hermes-bulk.lock\n")
    lines = blt.holder_lines("/run/user/1001/hermes-bulk.lock", text)
    assert len(lines) == 1
    assert f"pid {pid}" in lines[0]
    assert "elapsed=" in lines[0]


# ── P0: skip-rate is the damage signal ───────────────────────────────────────

def test_read_skip_counters_and_summary(tmp_path):
    (tmp_path / "collector.count").write_text("40\n")
    (tmp_path / "collector.attempts").write_text("148\n")
    (tmp_path / "exporter.count").write_text("32\n")
    (tmp_path / "exporter.attempts").write_text("148\n")
    counters = blt.read_skip_counters(tmp_path)
    assert counters["collector"] == {"skips": 40, "attempts": 148}
    summ = blt.skip_summary(counters)
    assert (summ["skips"], summ["attempts"]) == (72, 296)
    assert abs(summ["rate"] - 72 / 296) < 1e-9


def test_skip_rate_problem_fires_above_threshold(tmp_path):
    counters = {"collector": {"skips": 40, "attempts": 148}}
    summ = blt.skip_summary(counters)
    msg = blt.skip_rate_problem(counters, summ, 0.02, 20, tmp_path)
    assert msg is not None and "SKIP RATE" in msg and "collector 40/148" in msg


def test_skip_rate_problem_quiet_below_threshold_and_cold_start(tmp_path):
    healthy = {"a": {"skips": 1, "attempts": 500}}
    assert blt.skip_rate_problem(healthy, blt.skip_summary(healthy), 0.02, 20,
                                 tmp_path) is None
    cold = {"a": {"skips": 1, "attempts": 1}}          # 100 % but 1 attempt
    assert blt.skip_rate_problem(cold, blt.skip_summary(cold), 0.02, 20,
                                 tmp_path) is None


if __name__ == "__main__":
    test_self_test_passes()
    test_holder_vs_waiter_split()
    test_waiter_pids_matches_count()
    print("PASS bulk_lock_tripwire")
