"""Contract tests for the fleet-health async job (Phase 3.3, t_0b25ccf3).

The `waste_ratio` sensor (`scripts/fleet/fleet_health.py` ->
~/.hermes/bot/fleet_health.json) had NO schedule from 2026-10-01 because the
user systemd timer went inactive and nothing re-armed it, so the bleed guard's
efficiency brake was blind. The fix registers it as a bounded no_agent cron job
from role 64-maintenance with a committed wrapper + runbook. Assert that IaC
shape so a fresh `git clone` + `ansible-playbook playbook-maintenance.yml`
re-arms it.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles" / "64-maintenance"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
PLAYBOOK = (ROOT / "playbook-maintenance.yml").read_text()
RUNBOOK = ROOT / "docs" / "RUNBOOK-fleet-health.md"
WRAPPER = ROOT / "state" / "manager" / "scripts" / "fleet-health.sh"


def test_role_owns_the_job_and_is_wired_into_the_maintenance_playbook():
    assert "- 64-maintenance" in PLAYBOOK
    assert "fleet_health.py" in TASKS
    assert "fleet-health.sh" in TASKS


def test_job_is_registered_as_a_bounded_no_agent_local_cron():
    assert "cron create --no-agent --script fleet-health.sh" in TASKS
    assert "--name fleet-health" in TASKS
    assert "--deliver local" in TASKS
    # bounded schedule, no LLM wake
    assert '"*/5 * * * *"' in TASKS


def test_wrapper_is_committed_and_pushes_peer_health_without_buzz():
    assert WRAPPER.is_file(), "wrapper not committed"
    src = WRAPPER.read_text()
    assert "fleet_health.py" in src
    assert "--push" in src and "--no-buzz" in src


def test_runbook_documents_the_sensor_and_the_dead_timer_incident():
    assert RUNBOOK.is_file(), "runbook not committed"
    doc = RUNBOOK.read_text()
    assert "waste_ratio" in doc
    assert "bleed" in doc.lower()
    assert "2026-10-01" in doc  # the incident timestamp


def test_bleed_guard_still_enforces_waste_ratio():
    """The sensor is only useful if the guard's efficiency check is wired in."""
    guard = (ROOT / "scripts" / "monitors" / "system-bleed-guard.py").read_text()
    assert "_check_efficiency()" in guard
    # it must feed the `severe` breach set (enforce -> soft freeze), not be dead
    severe_line = [ln for ln in guard.splitlines() if ln.strip().startswith("severe =")]
    assert severe_line, "severe breach set not found"
    assert "eff_b" in severe_line[0]
