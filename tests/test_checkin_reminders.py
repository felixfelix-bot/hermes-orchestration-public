#!/usr/bin/env python3
"""Contract tests for the versioned check-in / archive reminder jobs."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "26-dispatch-balance"
DEFAULTS = (ROLE / "defaults" / "main.yml").read_text()
TASKS = (ROLE / "tasks" / "main.yml").read_text()
JOBS = [
    "checkin_20261030_followup.sh",
    "checkin_20261031.sh",
    "archive_reminder_20261112.sh",
    "archive_confirm_20261113.sh",
]
EXPECTED_SCHEDULES = {
    "checkin-20261030-followup": "0 17 30 10 *",
    "checkin-20261031": "0 9 31 10 *",
    "archive-reminder-20261112": "0 9 12 11 *",
    "archive-confirm-20261113": "0 9 13 11 *",
}


def test_scripts_exist_and_parse():
    sh = shutil.which("sh")
    assert sh, "no /bin/sh available"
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


def test_reminders_are_report_only():
    """The reminder scripts must not archive or delete anything."""
    for name in JOBS:
        text = (REPO / "scripts" / "fleet" / name).read_text().lower()
        for forbidden in ("stale_batch.py archive", "rm -", "kanban delete", "unlink "):
            assert forbidden not in text, f"{name} contains destructive token {forbidden!r}"
        assert "do not" in text or "reminder only" in text


def test_archive_dates_are_kept():
    text = (REPO / "docs" / "plans" / "checkin-2026-10-30.md").read_text()
    assert "2026-11-12 16:40" in text
    assert "2026-11-13 06:30" in text
    assert "archive-reminder-20261112" in text
