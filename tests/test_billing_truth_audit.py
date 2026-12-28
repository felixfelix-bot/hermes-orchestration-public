#!/usr/bin/env python3
"""Tests for billing_truth_audit.py (PLAN Layer 2, F5).

The seeded regression is a vendor-driven PLAN/MODE/QUOTA change: an energy->token
billing-mode switch (measured ~2x on the NW lane) or a kWh_included change must
FIRE; an unchanged vendor state must stay SILENT. Cache ratio / effective $/M /
kWh-per-billion are recorded every run.

EXIT CONTRACT (2026-10-10, commit 69bd2a5b): a COMPLETED run exits 0 -- the
finding is reported on stdout, which IS the delivery for a no_agent cron. A
non-zero exit is recorded by the scheduler as `failed`, so the old `exit 2` made
a correctly-working audit look broken (live job f3a19aa19c19), and
cron-failure-breaker pauses a job after 2 consecutive failures -- i.e. it would
have killed the monitor for doing its job. Non-zero is reserved for "the monitor
could not run" (vendor truth unreadable).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "billing_truth_audit.py"
TWIN = ROOT / "state" / "manager" / "scripts" / "billing_truth_audit.py"
CONFIG = ROOT / "state" / "fleet" / "vendor_truth_sources.json"
BASELINE = ROOT / "state" / "fleet" / "billing_truth_baseline.json"
FIX = ROOT / "tests" / "fixtures" / "truth"


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(CONFIG), *args],
        capture_output=True, text=True)


def test_unchanged_vendor_is_silent(tmp_path):
    r = _run("--vendor-file", str(FIX / "billing_baseline_vendor.json"),
             "--reference-file", str(BASELINE),
             "--state-file", str(tmp_path / "state.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert r.stdout.strip() == "", r.stdout


def test_energy_to_token_switch_is_reported_with_exit_zero(tmp_path):
    """A vendor plan/quota change must be REPORTED (exit 0), not read as failed."""
    r = _run("--vendor-file", str(FIX / "billing_switch_vendor.json"),
             "--reference-file", str(BASELINE),
             "--state-file", str(tmp_path / "state.json"))
    assert r.returncode == 0, (
        "a finding is a REPORT, not a failure -- got "
        f"{r.returncode}\n{r.stdout}\n{r.stderr}")
    out = r.stdout
    assert "billing_mode" in out, out
    assert "kwh_included" in out, out
    assert "energy" in out and "token" in out, out


def test_a_finding_is_reported_and_still_exits_zero(tmp_path):
    """The converse: the finding must NOT be swallowed to make the exit green.

    Both halves are asserted together so neither can be traded for the other --
    silencing the audit is not an acceptable way to make the job green.
    """
    r = _run("--vendor-file", str(FIX / "billing_switch_vendor.json"),
             "--reference-file", str(BASELINE),
             "--state-file", str(tmp_path / "state.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "[billing]" in r.stdout, r.stdout
    assert "CHANGED" in r.stdout, r.stdout
    assert "re-price the lane" in r.stdout, r.stdout


def test_json_mode_also_reports_with_exit_zero(tmp_path):
    """--json is the machine-readable path; same contract."""
    r = _run("--vendor-file", str(FIX / "billing_switch_vendor.json"),
             "--reference-file", str(BASELINE),
             "--state-file", str(tmp_path / "state.json"), "--json")
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert '"changes"' in r.stdout, r.stdout


def test_finding_is_a_report_but_an_unreadable_truth_is_not_green(tmp_path):
    """exit 1 stays reserved for "the monitor could not run".

    A completed run is 0 (finding or not); a run that cannot reach the vendor
    endpoint is a loud non-zero -- a void run must never look like a pass. The
    base_url is pointed at a non-resolving host so the failure is the DOCUMENTED
    path (fetch_vendor -> RuntimeError -> exit 1), not a crash.
    """
    cfg = json.loads(CONFIG.read_text())
    cfg["providers"]["neuralwatt"]["base_url"] = "http://audit-truth.invalid/v1"
    bad = tmp_path / "unreachable_sources.json"
    bad.write_text(json.dumps(cfg))
    finding = _run("--vendor-file", str(FIX / "billing_switch_vendor.json"),
                   "--reference-file", str(BASELINE),
                   "--state-file", str(tmp_path / "state.json"))
    broken = _run("--config", str(bad),
                  "--state-file", str(tmp_path / "state.json"))
    assert finding.returncode == 0, finding.stdout
    assert broken.returncode == 1, broken.stdout + broken.stderr
    assert "vendor fetch failed" in broken.stderr, broken.stderr


def test_record_state_persists_measured_values(tmp_path):
    sf = tmp_path / "state.json"
    r = _run("--vendor-file", str(FIX / "billing_baseline_vendor.json"),
             "--reference-file", str(BASELINE), "--state-file", str(sf))
    assert r.returncode == 0, r.stdout + r.stderr
    rec = json.loads(sf.read_text())["billing"]
    assert rec["plan"] == "pro"
    assert rec["billing_mode"] == "energy"
    assert rec["kwh_included"] == 13.3333
    assert rec["overage_rate_usd_per_kwh"] == 10.0
    assert rec["effective_usd_per_M"] is not None
    assert rec["cache_ratio"] is not None
    assert rec["kwh_per_billion_tokens"] is not None


def test_change_is_detected_against_previous_state(tmp_path):
    """Reference = the previous run's state file (the normal cron path)."""
    sf = tmp_path / "state.json"
    _run("--vendor-file", str(FIX / "billing_baseline_vendor.json"),
         "--state-file", str(sf))
    r = _run("--vendor-file", str(FIX / "billing_switch_vendor.json"),
             "--state-file", str(sf))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "billing_mode" in r.stdout


def test_repair_and_installed_copies_are_byte_identical():
    """They are byte-identical twins: role 53 installs scripts/fleet -> the
    profile home, and the mirrored copy under state/manager/scripts must not
    drift from it (a fix applied to one copy has twice failed to reach the
    running job)."""
    assert SCRIPT.read_bytes() == TWIN.read_bytes(), (
        "scripts/fleet/billing_truth_audit.py and "
        "state/manager/scripts/billing_truth_audit.py have diverged")
