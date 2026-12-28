#!/usr/bin/env python3
"""Tests for the state-sync cron + systemd timer wiring (kanban t_2288c9f2).

Covers three concerns mandated by the task body:
  1. the registered Hermes cron job JSON is valid (schedule, no_agent, deliver,
     script, workdir) and points at a script that actually exists;
  2. the systemd service/timer units are syntactically correct (Type=oneshot,
     ExecStart, OnCalendar 30-min interval, Persistent, WantedBy); and
  3. no secret files are referenced by the wiring (defence-in-depth alongside
     .gitignore).

Run:  /usr/bin/python3 -m pytest tests/test_state_sync_cron.py -v
"""
from __future__ import annotations

import configparser
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

# Repo root = parent of this tests/ directory.
REPO = Path(__file__).resolve().parent.parent
SYSTEMD = REPO / "systemd"
SERVICE = SYSTEMD / "hermes-state-sync.service"
TIMER = SYSTEMD / "hermes-state-sync.timer"
WRAPPER = REPO / "scripts" / "sync" / "state-sync-cron.sh"

EXPECTED_CRON_EXPR = "*/30 * * * *"
JOB_NAME = "state-sync"

HOME = Path.home()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _load_unit(path: Path) -> configparser.ConfigParser:
    """Parse a systemd unit file (INI-like, allows repeated keys)."""
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.read(path)
    return cp


def _find_registered_jobs() -> list[dict]:
    """Search every Hermes cron store for jobs named ``state-sync``.

    Looks in the global store and every profile's cron dir so the test passes
    regardless of which profile registered the job. Returns a list of job dicts.
    """
    candidates = [HOME / ".hermes" / "cron" / "jobs.json"]
    candidates += sorted((HOME / ".hermes" / "profiles").glob("*/cron/jobs.json"))
    jobs: list[dict] = []
    for path in candidates:
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        for job in data.get("jobs", []):
            if job.get("name") == JOB_NAME:
                jobs.append(job)
    # Dedupe by id (the same job may show in global + profile stores).
    seen, unique = set(), []
    for j in jobs:
        if j.get("id") not in seen:
            seen.add(j.get("id"))
            unique.append(j)
    return unique


def _valid_5field_cron(expr: str) -> bool:
    """Lightweight check that ``expr`` is a 5-field cron with a 30-min cadence."""
    fields = expr.split()
    if len(fields) != 5:
        return False
    minute = fields[0]
    return minute in {"*/30", "0,30"} or (
        "/" in minute and minute.endswith("/30")
    )


def _systemd_calendar_interval(expr: str) -> int | None:
    """Return the minute delta between successive OnCalendar elapses, or None."""
    analyzer = shutil.which("systemd-analyze")
    if not analyzer:
        return None
    r = subprocess.run(
        [analyzer, "calendar", "--iterations=2", expr],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return None
    return 30 if "00/30:00" in r.stdout or "0/30" in r.stdout else None


# --------------------------------------------------------------------------- #
# Files exist
# --------------------------------------------------------------------------- #
def test_unit_files_exist():
    assert SERVICE.is_file(), f"missing {SERVICE}"
    assert TIMER.is_file(), f"missing {TIMER}"


def test_wrapper_exists_and_is_shell():
    assert WRAPPER.is_file(), f"missing {WRAPPER}"
    head = WRAPPER.read_text(errors="replace").splitlines()[0:2]
    assert any("bash" in h for h in head), "wrapper must be a bash script"


# --------------------------------------------------------------------------- #
# Registered Hermes cron job (the live JSON the scheduler reads)
# --------------------------------------------------------------------------- #
def test_cron_job_registered():
    jobs = _find_registered_jobs()
    assert jobs, (
        f"No Hermes cron job named '{JOB_NAME}' found in any "
        "~/.hermes cron store. Register it with the cronjob tool."
    )


@pytest.fixture(scope="module")
def job():
    jobs = _find_registered_jobs()
    if not jobs:
        pytest.skip("state-sync cron job not registered on this machine")
    return jobs[0]


def test_cron_job_json_valid(job):
    # Core shape.
    assert job.get("name") == JOB_NAME
    assert job.get("no_agent") is True, "must be a script-only (no_agent) job"
    assert job.get("enabled") is True
    assert job.get("state") in {"scheduled", "running", "paused", None}


def test_cron_schedule_is_every_30_minutes(job):
    sched = job.get("schedule", {})
    expr = sched.get("expr") or job.get("schedule_display") or ""
    assert expr == EXPECTED_CRON_EXPR, f"schedule expr={expr!r}"
    assert _valid_5field_cron(expr), f"not a valid 5-field 30-min cron: {expr!r}"


def test_cron_deliver_is_local(job):
    assert job.get("deliver") == "local", (
        "deliver must be 'local' (silent on success, alerts on error)"
    )


def test_cron_script_targeted_and_present(job):
    script_name = job.get("script")
    assert script_name, "job has no script field"
    # no_agent jobs run scripts under ~/.hermes/scripts/.
    runtime = HOME / ".hermes" / "scripts" / script_name
    assert runtime.is_file(), (
        f"cron script {runtime} does not exist — install the wrapper first"
    )
    assert os.access(runtime, os.X_OK), f"{runtime} is not executable"


def test_cron_workdir_points_at_repo(job):
    workdir = job.get("workdir")
    assert workdir, "job has no workdir"
    assert Path(workdir).is_absolute(), f"workdir not absolute: {workdir!r}"
    assert workdir.endswith("hermes-orchestration"), (
        f"workdir should be the hermes-orchestration checkout, got {workdir!r}"
    )


# --------------------------------------------------------------------------- #
# systemd service unit
# --------------------------------------------------------------------------- #
def test_service_parses():
    cp = _load_unit(SERVICE)
    assert cp.has_section("Unit")
    assert cp.has_section("Service")


def test_service_is_oneshot_and_runs_state_sync():
    cp = _load_unit(SERVICE)
    svc = cp["Service"]
    assert svc.get("Type", "").strip() == "oneshot"
    execstart = svc.get("ExecStart", "")
    assert "python3" in execstart, "ExecStart must invoke python3"
    assert "state_sync.py" in execstart, "ExecStart must run state_sync.py"
    wd = svc.get("WorkingDirectory", "")
    assert "hermes-orchestration" in wd, "WorkingDirectory must be the repo checkout"


def test_service_safe_on_missing_script():
    """ConditionPathExists keeps the unit from starting before the script lands."""
    cp = _load_unit(SERVICE)
    cond = cp["Unit"].get("ConditionPathExists", "")
    assert "state_sync.py" in cond, (
        "Unit should guard on the script existing (ConditionPathExists)"
    )


# --------------------------------------------------------------------------- #
# systemd timer unit
# --------------------------------------------------------------------------- #
def test_timer_parses():
    cp = _load_unit(TIMER)
    assert cp.has_section("Timer")
    assert cp.has_section("Install")


def test_timer_every_30_minutes():
    cp = _load_unit(TIMER)
    oncal = cp["Timer"].get("OnCalendar", "").strip()
    assert oncal, "OnCalendar is empty"
    delta = _systemd_calendar_interval(oncal)
    assert delta == 30, (
        f"OnCalendar {oncal!r} does not normalize to a 30-minute interval "
        f"(got delta={delta})"
    )


def test_timer_persistent_and_installed():
    cp = _load_unit(TIMER)
    timer = cp["Timer"]
    assert timer.get("Persistent", "").strip().lower() == "true", (
        "Persistent=true is required so a missed run is caught up after boot"
    )
    wanted = cp["Install"].get("WantedBy", "").strip()
    assert "timers.target" in wanted, "WantedBy must include timers.target"


# --------------------------------------------------------------------------- #
# systemd-analyze verify (authoritative syntax check) + secrets guard
# --------------------------------------------------------------------------- #
def test_systemd_analyze_verify_clean():
    analyzer = shutil.which("systemd-analyze")
    if not analyzer:
        pytest.skip("systemd-analyze not available")
    r = subprocess.run(
        [analyzer, "verify", "--user", str(SERVICE), str(TIMER)],
        capture_output=True, text=True,
    )
    # systemd-analyze emits warnings for unrelated system units too (e.g.
    # spice-vdagent); only errors naming OUR units are failures.
    our_errors = [
        ln for ln in (r.stdout + r.stderr).splitlines()
        if ln and "hermes-state-sync" in ln
    ]
    assert not our_errors, f"systemd-analyze verify flagged our units: {our_errors}"


def test_no_secret_files_referenced():
    """The wiring must never reference .env / auth.json / *.db."""
    blob = "\n".join(
        p.read_text(errors="replace")
        for p in (SERVICE, TIMER, WRAPPER) if p.is_file()
    )
    for secret in (".env", "auth.json", "state.db", "kanban.db"):
        assert secret not in blob, f"secret path {secret!r} referenced in wiring"


def test_gitignore_excludes_secrets():
    gi = (REPO / ".gitignore").read_text(errors="replace")
    assert ".env" in gi, ".gitignore must exclude .env"
