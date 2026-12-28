"""Tests for scripts/governance/cron_failure_breaker.py.

The breaker enforces the operator's rule (2026-10-09): a cron job that fails
gets TWO tries, then it stops paging and gets investigated. It ran on the real
fleet after `fleet-visibility` failed 5/5 runs and three other jobs
(kalman-dashboard-refresh 12, session-health 8, blossom-wot-cleanup 5) were
found paging on a loop.

These tests exercise the PURE decision function (no sqlite, no CLI) plus one
integration test over a throwaway executions.db.
"""

import json
import os
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts", "governance"))

from cron_failure_breaker import decide, forget_recovered, load_executions  # noqa: E402


def _rows(*specs):
    """specs: ("failed"|"completed", "2026-10-09 11:00:00", "err") — newest first."""
    return list(specs)


JOBS = {"aaa": {"name": "fleet-visibility", "enabled": True},
        "bbb": {"name": "healthy-job", "enabled": True}}


def test_two_consecutive_failures_quarantines():
    ex = {"aaa": _rows(("failed", "2026-10-09 11:45:00", "Script exited with code 1\nstdout:\nX"),
                       ("failed", "2026-10-09 11:30:00", "Script exited with code 1"))}
    out = decide(JOBS, ex, 2, {})
    assert [q.job_id for q in out] == ["aaa"]
    assert out[0].fails == 2
    assert out[0].name == "fleet-visibility"
    assert "Script exited with code 1" in out[0].error


def test_single_failure_is_not_enough():
    """One failure is a blip; the rule is two tries."""
    ex = {"aaa": _rows(("failed", "2026-10-09 11:45:00", "boom"),
                       ("completed", "2026-10-09 11:30:00", ""))}
    assert decide(JOBS, ex, 2, {}) == []


def test_a_completed_run_breaks_the_streak():
    ex = {"aaa": _rows(("failed", "2026-10-09 11:45:00", "boom"),
                       ("completed", "2026-10-09 11:30:00", ""),
                       ("failed", "2026-10-09 11:15:00", "boom"))}
    assert decide(JOBS, ex, 2, {}) == []


def test_healthy_job_never_quarantines():
    ex = {"bbb": _rows(("completed", "2026-10-09 11:45:00", ""),
                       ("completed", "2026-10-09 11:30:00", ""))}
    assert decide(JOBS, ex, 2, {}) == []


def test_in_flight_rows_are_not_counted_as_failures():
    """A claimed/running row must not extend a failure streak."""
    ex = {"aaa": _rows(("claimed", "2026-10-09 11:50:00", ""),
                       ("failed", "2026-10-09 11:45:00", "boom"),
                       ("failed", "2026-10-09 11:30:00", "boom"))}
    assert [q.job_id for q in decide(JOBS, ex, 2, {})] == ["aaa"]


def test_already_announced_job_is_not_announced_twice():
    ex = {"aaa": _rows(("failed", "2026-10-09 11:45:00", "boom"),
                       ("failed", "2026-10-09 11:30:00", "boom"))}
    assert decide(JOBS, ex, 2, {"aaa": {"announced_at": 1}}) == []


def test_disabled_job_is_left_alone():
    jobs = {"aaa": {"name": "off", "enabled": False}}
    ex = {"aaa": _rows(("failed", "2026-10-09 11:45:00", "boom"),
                       ("failed", "2026-10-09 11:30:00", "boom"))}
    assert decide(jobs, ex, 2, {}) == []


def test_max_fails_is_configurable():
    ex = {"aaa": _rows(("failed", "2026-10-09 11:45:00", "boom"),
                       ("failed", "2026-10-09 11:30:00", "boom"),
                       ("failed", "2026-10-09 11:15:00", "boom"))}
    assert decide(JOBS, ex, 2, {}) != []
    assert [q.fails for q in decide(JOBS, ex, 3, {})] == [3]


def test_recovery_drops_the_job_from_state():
    ex = {"aaa": _rows(("completed", "2026-10-09 12:00:00", ""),
                       ("failed", "2026-10-09 11:45:00", "boom"))}
    assert forget_recovered({"aaa": {"announced_at": 1}, "zzz": {"announced_at": 1}},
                            JOBS, ex) == {"zzz": {"announced_at": 1}}


def test_multi_line_error_is_flattened_to_one_line():
    ex = {"aaa": _rows(("failed", "2026-10-09 11:45:00", "Script exited with code 1\nstdout:\nLINE2\nLINE3"),
                       ("failed", "2026-10-09 11:30:00", "boom"))}
    out = decide(JOBS, ex, 2, {})
    assert "\n" not in out[0].error
    assert "Script exited with code 1" in out[0].error


# --- integration: real sqlite --------------------------------------------------


def _make_db(path, rows):
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE executions (
        id TEXT PRIMARY KEY, job_id TEXT NOT NULL, source TEXT NOT NULL,
        process_id TEXT NOT NULL, pid INTEGER NOT NULL, process_started_at INTEGER,
        status TEXT NOT NULL CHECK(status IN
          ('claimed','running','completed','failed','unknown')),
        claimed_at TEXT NOT NULL, started_at TEXT, finished_at TEXT, error TEXT)""")
    for i, (job_id, status, claimed_at, error) in enumerate(rows):
        con.execute("INSERT INTO executions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f"e{i}", job_id, "sched", "p", 1, 0, status, claimed_at, None, None, error))
    con.commit()
    con.close()


def test_load_executions_orders_newest_first_and_skips_missing_db(tmp_path):
    db = tmp_path / "executions.db"
    _make_db(db, [("aaa", "failed", "2026-10-09 11:30:00", "older"),
                  ("aaa", "failed", "2026-10-09 11:45:00", "newer"),
                  ("bbb", "completed", "2026-10-09 11:40:00", "")])
    ex = load_executions([str(db), str(tmp_path / "does-not-exist.db")])
    assert [r[0] for r in ex["aaa"]] == ["failed", "failed"]
    assert ex["aaa"][0][2] == "newer"
    assert ex["bbb"][0][0] == "completed"


def test_cli_dry_run_reports_without_pausing(tmp_path, capsys):
    db = tmp_path / "executions.db"
    _make_db(db, [("aaa", "failed", "2026-10-09 11:45:00", "boom"),
                  ("aaa", "failed", "2026-10-09 11:30:00", "boom")])
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps({"jobs": [{"id": "aaa", "name": "fleet-visibility", "enabled": True}]}))
    state = tmp_path / "state.json"
    rc = subprocess.run([sys.executable,
                         os.path.join(HERE, "..", "scripts", "governance", "cron_failure_breaker.py"),
                         "--db", str(db), "--jobs", str(jobs), "--state", str(state),
                         "--dry-run"], capture_output=True, text=True)
    assert rc.returncode == 0, rc.stderr
    assert "CRON-BREAKER" in rc.stdout
    assert "fleet-visibility" in rc.stdout
    assert "would pause" in rc.stdout
    # dry-run must not write state
    assert not state.exists()


def test_cli_is_silent_when_everything_is_healthy(tmp_path):
    db = tmp_path / "executions.db"
    _make_db(db, [("aaa", "completed", "2026-10-09 11:45:00", ""),
                  ("aaa", "completed", "2026-10-09 11:30:00", "")])
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps({"jobs": [{"id": "aaa", "name": "fine", "enabled": True}]}))
    rc = subprocess.run([sys.executable,
                         os.path.join(HERE, "..", "scripts", "governance", "cron_failure_breaker.py"),
                         "--db", str(db), "--jobs", str(jobs),
                         "--state", str(tmp_path / "state.json")],
                        capture_output=True, text=True)
    assert rc.returncode == 0, rc.stderr
    assert rc.stdout == ""
