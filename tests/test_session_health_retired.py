"""Guard test: the `session_health` watchdog is retired (D-176).

`session_health.py` was a fleet-authored reset-by-amnesia watchdog that predates
the operator decision D-176 (`session_reset.mode = none`; "memory is reclaimed by
compaction, not by amnesia"). It is superseded by the governed compression valve
and the gateway's native compression-exhaustion auto-reset
(`gateway/run.py` #9893). This test is the regression guard for the retirement:
it fails while any artifact of the watchdog lingers.

It asserts *declarations and artifacts* (a config-as-code job entry and file
existence), not source text — the "packaging invariant" class, which is a
legitimate behavioural contract.
"""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DESIRED_CRON = REPO_ROOT / "config" / "desired" / "cron" / "jobs.desired.json"

RETIRED_SCRIPTS = [
    REPO_ROOT / "scripts" / "engine" / "session_health.py",
    REPO_ROOT / "state" / "manager" / "scripts" / "session_health.py",
]


def _desired_jobs() -> dict:
    data = json.loads(DESIRED_CRON.read_text())
    return data.get("jobs", data)


def test_no_session_health_job_in_desired_cron():
    jobs = _desired_jobs()
    names = {
        (job.get("name") or "")
        for job in (jobs.values() if isinstance(jobs, dict) else jobs)
    }
    assert "session-health" not in names, (
        "session-health cron job must be absent from config-as-code; "
        "it was retired under D-176"
    )


def test_session_health_scripts_are_deleted():
    for path in RETIRED_SCRIPTS:
        assert not path.exists(), f"retired script still present: {path}"


def test_no_session_health_reference_in_desired_config():
    # config-as-code is the single source of truth; no desired entry may
    # re-introduce the watchdog in any profile/board/cron delta.
    desired = REPO_ROOT / "config" / "desired"
    offenders = []
    for path in desired.rglob("*"):
        if not path.is_file():
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        if "session_health" in text or "session-health" in text:
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == [], f"session_health still referenced in config-as-code: {offenders}"
