#!/usr/bin/env python3
"""Contract tests for the versioned ops follow-up reminders (2026-10-31+)."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "26-dispatch-balance"
DEFAULTS = (ROLE / "defaults" / "main.yml").read_text()
TASKS = (ROLE / "tasks" / "main.yml").read_text()

JOBS = [
    "ops_issue_agentmemory_20261031.sh",
    "ops_issue_soak_20261031.sh",
    "ops_issue_nightly_sweep_20261101.sh",
    "tollgate_client_session_20261101.sh",
    "ops_issue_xfamily_review_20261102.sh",
    "ops_issue_node-a_units_20261103.sh",
]
EXPECTED_SCHEDULES = {
    "ops-issue-agentmemory-20261031": "0 10 31 10 *",
    "ops-issue-soak-20261031": "15 13 31 10 *",
    "ops-issue-nightly-sweep-20261101": "0 9 1 11 *",
    "tollgate-client-session-20261101": "0 10 1 11 *",
    "ops-issue-xfamily-review-20261102": "0 9 2 11 *",
    "ops-issue-node-a-units-20261103": "0 9 3 11 *",
}


def test_scripts_exist_and_parse():
    sh = shutil.which("sh")
    assert sh
    for name in JOBS:
        for base in (REPO / "scripts" / "fleet", REPO / "state" / "manager" / "scripts"):
            p = base / name
            assert p.is_file(), f"missing {p}"
            assert p.stat().st_mode & 0o111, f"not executable: {p}"
            subprocess.run([sh, "-n", str(p)], check=True)


def test_role_installs_all_scripts():
    for name in JOBS:
        assert name in TASKS, f"role 26 does not install {name}"


def test_schedules_are_declared():
    for name, sched in EXPECTED_SCHEDULES.items():
        assert name in DEFAULTS, f"missing job {name} in role defaults"
        assert sched in DEFAULTS, f"missing schedule {sched} for {name}"


def test_each_reminder_has_session_context():
    for name in JOBS:
        text = (REPO / "scripts" / "fleet" / name).read_text()
        assert "opencode" in text, f"{name} has no opencode bootstrap"
        assert "cd ~/hermes-orchestration" in text or "cd ~/worktrees/" in text, \
            f"{name} has no working-directory bootstrap"
        assert "docs/plans/checkin-2026-10-30-remediation.md" in text or \
            "tollgate-client" in text, f"{name} has no issue context anchor"


def test_tollgate_client_reminder_has_repo_and_pr_context():
    text = (REPO / "scripts" / "fleet" / "tollgate_client_session_20261101.sh").read_text()
    for token in ("tollgate-client", "pr/android-safe-foreground", "920a462",
                  "REPORT.md", "docs/budget-store.md", "docs/durable-send-state.md"):
        assert token in text, f"missing tollgate-client context: {token}"
    assert "auto-buy" in text and "real payments" in text


def test_reminders_are_report_only():
    for name in JOBS:
        text = (REPO / "scripts" / "fleet" / name).read_text().lower()
        for forbidden in ("stale_batch.py archive", "rm -", "kanban delete", "unlink "):
            assert forbidden not in text, f"{name} contains destructive token {forbidden!r}"
