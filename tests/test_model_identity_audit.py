#!/usr/bin/env python3
"""Tests for model_identity_audit.py (PLAN Layer 2, F3).

The seeded regression is the REAL incident: aliases ``deepseek-v4-flash`` and
``deepseek-v4-flash-0731`` pointing at the OLDER V4 while ``deepseek/deepseek-flash``
is V4.1 (~4.9B tok/mo, ~20% of the family, to legacy endpoints), plus a tier that
named an id absent from ``PROVIDER_MODELS`` and only appeared to work via an alias
rewrite. The audit must FIRE on the fixture and stay SILENT on the current state.

EXIT CONTRACT (2026-10-10, commit 69bd2a5b): a COMPLETED run exits 0 -- the
finding is reported on stdout, which IS the delivery for a no_agent cron. A
non-zero exit is recorded by the scheduler as `failed`, so the old `exit 2` made
a correctly-working audit look broken (live job f81c3daa1669), and
cron-failure-breaker pauses a job after 2 consecutive failures -- i.e. it would
have killed the monitor for doing its job. Non-zero is reserved for "the monitor
could not run" (inputs unreadable, truth missing).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "model_identity_audit.py"
TWIN = ROOT / "state" / "manager" / "scripts" / "model_identity_audit.py"
CONFIG = ROOT / "state" / "fleet" / "vendor_truth_sources.json"
FIX = ROOT / "tests" / "fixtures" / "truth"


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(CONFIG), *args],
        capture_output=True, text=True)


def test_incident_fixture_fires_and_reports_with_exit_zero():
    """The real incident must be REPORTED, loudly, on stdout.

    Exit code must be 0: for a no_agent cron the stdout IS the delivery, and a
    non-zero exit is recorded as `failed`. Exit 2 here is the whole reason job
    f81c3daa1669 would read as failing while doing its job.
    """
    r = _run("--aliases-file", str(FIX / "identity_incident_aliases.json"),
             "--tiers-file", str(FIX / "identity_incident_tiers.yaml"),
             "--retired-file", str(FIX / "identity_incident_retired.json"),
             "--provider-lists-file", str(FIX / "identity_provider_lists.json"))
    assert r.returncode == 0, (
        "a finding is a REPORT, not a failure -- got "
        f"{r.returncode}\n{r.stdout}\n{r.stderr}")
    out = r.stdout
    # the alias that pointed at the older V4 / retired canonical
    assert "deepseek-v4-flash" in out, out
    assert "C-not-retired" in out, out
    # the tier id absent from every provider list
    assert "deepseek/deepseek-v4-ghost" in out, out
    assert "A-resolvable" in out, out
    # the ambiguous "one spelling, two canonicals" chain
    assert "B-deterministic" in out, out


def test_a_finding_is_reported_and_still_exits_zero():
    """The converse: the finding must NOT be swallowed to make the exit green.

    Both halves are asserted together so neither can be traded for the other --
    silencing the audit is not an acceptable way to make the job green.
    """
    r = _run("--aliases-file", str(FIX / "identity_incident_aliases.json"),
             "--tiers-file", str(FIX / "identity_incident_tiers.yaml"),
             "--provider-lists-file", str(FIX / "identity_provider_lists.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "[identity]" in r.stdout, r.stdout
    assert "identity violation(s)" in r.stdout, r.stdout


def test_json_mode_also_reports_with_exit_zero():
    """--json is the machine-readable path; same contract."""
    r = _run("--aliases-file", str(FIX / "identity_incident_aliases.json"),
             "--tiers-file", str(FIX / "identity_incident_tiers.yaml"),
             "--json")
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert '"findings"' in r.stdout, r.stdout


def test_current_state_is_silent():
    """The post-consolidation repo state must pass (exit 0, no output)."""
    r = _run()
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert r.stdout.strip() == "", r.stdout


def test_unresolvable_id_is_reported_on_repo_state():
    """A tier naming a ghost id must be reported even with the real registry."""
    r = _run("--tiers-file", str(FIX / "identity_incident_tiers.yaml"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "deepseek/deepseek-v4-ghost" in r.stdout


def test_missing_truth_fails_loud():
    """No provider lists at all -> exit 1, never silent-green.

    exit 1 stays reserved for "the monitor could not run": a void run must never
    look like a pass, and it is NOT the same thing as a finding.
    """
    r = _run("--registry-file", "/tmp/definitely-empty-registry.json")
    assert r.returncode == 1, r.stdout + r.stderr


def test_repair_and_installed_copies_are_byte_identical():
    """They are byte-identical twins: role 53 installs scripts/fleet -> the
    profile home, and the mirrored copy under state/manager/scripts must not
    drift from it (a fix applied to one copy has twice failed to reach the
    running job)."""
    assert SCRIPT.read_bytes() == TWIN.read_bytes(), (
        "scripts/fleet/model_identity_audit.py and "
        "state/manager/scripts/model_identity_audit.py have diverged")
