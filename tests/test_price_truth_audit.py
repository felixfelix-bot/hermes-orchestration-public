#!/usr/bin/env python3
"""Tests for price_truth_audit.py (PLAN Layer 2, F1).

The seeded regression is the REAL 2026-09-27 incident: our converged belief
$0.003807/M vs the NeuralWatt ledger $0.0697/M (18x), which drained the prepaid
pool silently for weeks. The audit must FIRE on that fixture and stay SILENT
when our belief equals what the vendor billed.

EXIT CONTRACT (2026-10-10, commit 69bd2a5b): a COMPLETED run exits 0 -- the
finding is reported on stdout, which IS the delivery for a no_agent cron. A
non-zero exit is recorded by the scheduler as `failed`, so the old `exit 2`
made a correctly-working audit look broken: live job 2dc52d0519bc carried
`last_status=error` on 10 of its last 10 runs (2026-09-09..2026-10-10) while
every one of those runs had in fact produced its finding. Non-zero is reserved
for "the monitor could not run" (truth source unfetchable).

Hermetic: the vendor payload is injected from a fixture file, so CI never calls
a vendor. A separate live smoke path (`--live`) is exercised outside CI.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "price_truth_audit.py"
TWIN = ROOT / "state" / "manager" / "scripts" / "price_truth_audit.py"
CONFIG = ROOT / "state" / "fleet" / "vendor_truth_sources.json"
FIX = ROOT / "tests" / "fixtures" / "truth"


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(CONFIG), *args],
        capture_output=True, text=True)


def test_incident_fixture_fires_and_names_the_numbers():
    """The 18x NeuralWatt mispricing must be REPORTED, loudly, on stdout.

    Exit code must be 0: for a no_agent cron the stdout IS the delivery, and a
    non-zero exit is recorded as `failed`. Exit 2 here was the whole reason the
    job read as failing 10/10 runs for two weeks while doing its job.
    """
    r = _run("--vendor-file", str(FIX / "price_incident_vendor.json"),
             "--claim-file", str(FIX / "price_incident_claim.json"),
             "--as-of", "2026-09-27")
    assert r.returncode == 0, (
        "a finding is a REPORT, not a failure -- got "
        f"{r.returncode}\n{r.stdout}\n{r.stderr}")
    out = r.stdout
    assert "0.003807" in out, out          # OUR claim
    assert "0.0697" in out, out            # the VENDOR's billed rate
    assert "18.3x" in out, out             # the incident ratio, vendor/our
    assert "money at stake" in out, out


def test_a_finding_is_reported_and_still_exits_zero():
    """The converse: the finding must NOT be swallowed to make the exit green.

    Both halves are asserted together so neither can be traded for the other --
    silencing the audit is not an acceptable way to make the job green.
    """
    r = _run("--vendor-file", str(FIX / "price_incident_vendor.json"),
             "--claim-file", str(FIX / "price_incident_claim.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "[price-truth]" in r.stdout, r.stdout
    assert "belief-vs-truth violation(s)" in r.stdout, r.stdout


def test_json_mode_also_reports_with_exit_zero():
    """--json is the machine-readable path; same contract."""
    r = _run("--vendor-file", str(FIX / "price_incident_vendor.json"),
             "--claim-file", str(FIX / "price_incident_claim.json"), "--json")
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert '"findings"' in r.stdout, r.stdout


def test_finding_is_a_report_but_a_broken_run_is_not_green():
    """exit 1 stays reserved for "the monitor could not run".

    A completed run is 0 (finding or not); a run that cannot evaluate the truth
    source stays a loud non-zero -- a void run must never look like a pass.
    """
    finding = _run("--vendor-file", str(FIX / "price_incident_vendor.json"),
                   "--claim-file", str(FIX / "price_incident_claim.json"))
    broken = _run("--vendor-file", str(FIX / "does-not-exist.json"))
    assert finding.returncode == 0, finding.stdout
    assert broken.returncode == 1, broken.stdout


def test_repair_and_installed_copies_are_byte_identical():
    """They are byte-identical twins: role 53 installs scripts/fleet -> the
    profile home, and the mirrored copy under state/manager/scripts must not
    drift from it (a fix applied to one copy has twice failed to reach the
    running job)."""
    assert SCRIPT.read_bytes() == TWIN.read_bytes(), (
        "scripts/fleet/price_truth_audit.py and "
        "state/manager/scripts/price_truth_audit.py have diverged")


def test_consistent_fixture_is_silent():
    """claimed == billed -> no output, exit 0."""
    r = _run("--vendor-file", str(FIX / "price_consistent_vendor.json"),
             "--claim-file", str(FIX / "price_consistent_claim.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert r.stdout.strip() == "", r.stdout
    assert r.stderr.strip() == "", r.stderr


def test_as_of_is_supported():
    """--as-of must be accepted so history can be replayed."""
    r = _run("--vendor-file", str(FIX / "price_consistent_vendor.json"),
             "--claim-file", str(FIX / "price_consistent_claim.json"),
             "--as-of", "2026-09-27")
    assert r.returncode == 0, r.stdout + r.stderr


def test_missing_truth_source_is_not_silent_green():
    """An unevaluatable run fails loud (exit 1), never passes silently."""
    r = _run("--vendor-file", str(FIX / "does-not-exist.json"))
    assert r.returncode == 1, r.stdout


def test_no_key_value_ever_printed():
    """Auth is by env-var NAME; no secret value may reach output."""
    r = _run("--vendor-file", str(FIX / "price_incident_vendor.json"),
             "--claim-file", str(FIX / "price_incident_claim.json"))
    assert "sk-" not in r.stdout and "sk-" not in r.stderr


# ── source matching (t_0cfd0899) ────────────────────────────────────────────
# OpenRouter's catalog card is the price of ONE listing (the model's default
# route). For a lane we PIN to a specific upstream, that is NOT the like-for-like
# truth — the pinned upstream's own published card is (see
# state/fleet/vendor_truth_sources.json → providers.openrouter
# .per_model_rate_source). Comparing against the catalog anyway is how the audit
# reported 3 phantom violations for that lane every day.

def test_pinned_lane_is_compared_against_the_pinned_upstream_card():
    """Our claim == the pinned upstream's card, catalog is 3x different ⇒ silent.

    Against the SYMMETRIC fixture where only the catalog card exists this same
    claim must fire - proving the audit really uses the pinned listing.
    """
    r = _run("--vendor-file", str(FIX / "or_pinned_vendor.json"),
             "--claim-file", str(FIX / "or_pinned_claim.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert r.stdout.strip() == "", r.stdout
    assert r.stderr.strip() == "", r.stderr


def test_pinned_lane_drift_fires_and_names_the_pinned_upstream():
    """The upstream re-priced 3x/15x: the invariant must fail, against the
    PINNED listing's numbers (not the catalog's $0.30).

    Exit 0 per the exit contract (commit 69bd2a5b): a finding is a REPORT,
    never a failure — this assertion was left at the pre-contract exit 2.
    """
    r = _run("--json", "--vendor-file", str(FIX / "or_pinned_drifted_vendor.json"),
             "--claim-file", str(FIX / "or_pinned_claim.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    payload = json.loads(r.stdout)
    assert payload["findings"], payload
    assert {f["vendor_source"] for f in payload["findings"]} == \
        {"endpoints[InferenceNet]"}, payload
    assert "deepseek/deepseek-v4.1-flash" in {f["model"] for f in payload["findings"]}
    assert any(f["vendor"] == pytest.approx(0.315) for f in payload["findings"]), payload
    assert not any(f["vendor"] == pytest.approx(0.30) for f in payload["findings"]), payload


def test_pinned_lane_without_its_endpoint_list_fails_loud():
    """A declared source that cannot be evaluated is exit 1, never a silent
    fall-back to a different listing's price."""
    r = _run("--vendor-file", str(FIX / "or_pinned_no_endpoints_vendor.json"),
             "--claim-file", str(FIX / "or_pinned_claim.json"))
    assert r.returncode == 1, f"{r.stdout}\n{r.stderr}"
    assert "model_endpoints" in r.stderr, r.stderr


# ── measured_only (energy lane) ─────────────────────────────────────────────

def test_energy_lane_with_a_list_seed_claim_is_skipped_with_a_reason():
    """The live neuralwatt line: vendor = account-amortised realised rate,
    our side = provider-level LIST seed ⇒ not like-for-like. The audit must
    skip it, and say so when asked."""
    r = _run("--verbose", "--vendor-file", str(FIX / "price_consistent_vendor.json"),
             "--claim-file", str(FIX / "energy_seed_only_claim.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "SKIPPED neuralwatt" in r.stdout, r.stdout


def test_energy_skip_is_silent_by_default_and_recorded_in_json():
    """A skip must not be a finding (the scheduler run stays quiet) and must not
    be a mute either: --json always carries the reason + the config citation."""
    args = ("--vendor-file", str(FIX / "price_consistent_vendor.json"),
            "--claim-file", str(FIX / "energy_seed_only_claim.json"))
    quiet = _run(*args)
    assert quiet.returncode == 0 and quiet.stdout.strip() == "", quiet.stdout

    r = _run("--json", *args)
    assert r.returncode == 0, r.stdout
    payload = json.loads(r.stdout)
    assert payload["findings"] == [], payload
    skip = payload["skipped"][0]
    assert skip["provider"] == "neuralwatt"
    assert skip["component"] == "effective_usd_per_M"
    assert skip["mode"] == "measured_only"
    assert skip["citation"], "a skip must cite the decision that authorised it"


def test_energy_lane_still_fires_when_our_side_is_realised():
    """measured_only only skips when our side is a list seed - a realised claim
    is still compared (this is the 2026-09-27 incident, re-asserted here so the
    skip can never grow into 'this lane is unchecked').

    Exit 0 per the exit contract (commit 69bd2a5b): the finding is reported on
    stdout — this assertion was left at the pre-contract exit 2.
    """
    r = _run("--vendor-file", str(FIX / "price_incident_vendor.json"),
             "--claim-file", str(FIX / "price_incident_claim.json"))
    assert r.returncode == 0, f"{r.stdout}\n{r.stderr}"
    assert "belief-vs-truth violation(s)" in r.stdout, r.stdout

