#!/usr/bin/env python3
"""anomaly-dm-digest must CARRY the truth-price audit's finding.

Why this exists: job 2dc52d0519bc (truth-price-audit) was flipped to
deliver=local by the 2026-10-09 cron-delivery hardening (plan D1 — a no_agent
job delivering off-box needs an LLM to format a failure before it can be
delivered, so a quota outage replaces the finding with the delivery error).
The digest is now that job's reader. Making a job local WITHOUT adding it here
would not fix it, it would silence it — so this test pins the coverage.

The digest is edge-triggered: a first-time finding is NEVER silenced, an
unchanged finding set stays quiet, and recovery prints once. The price-truth
summary deliberately drops the volatile numbers (a live account-realized
effective rate moves every tick) — a volatile field in the fingerprint was the
2026-09-21 dedup bug (the 429 count moving 30->31 re-alerted every tick).
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "state" / "manager" / "scripts" / "anomaly-dm-digest.sh"
JOB = "2dc52d0519bc"

FINDING = """# Cron Job: truth-price-audit

**Job ID:** 2dc52d0519bc
**Run Time:** 2026-10-10 06:28:18
**Mode:** no_agent (script)
**Status:** ok

[price-truth] neuralwatt effective_usd_per_M: our=2.210000 vendor=0.033285 ratio=66.40x delta=6540% (invariant |our-vendor|/vendor < 5%)
    money at stake: $11216.37 over 5152.9 Mtok (claim source: seed (_SEED_RATES))
[price-truth] openrouter:z-ai/glm-5.2 input: our=0.630000 vendor=0.060000 ratio=10.50x delta=950% (invariant |our-vendor|/vendor < 5%)
[price-truth] 2 belief-vs-truth violation(s) (source: vendor_truth_sources.json)
"""

SILENT = """# Cron Job: truth-price-audit

**Job ID:** 2dc52d0519bc
**Run Time:** 2026-10-10 06:28:18
**Mode:** no_agent (script)
**Status:** silent (empty output)
"""


def _run(tmp_path: Path, content: str) -> subprocess.CompletedProcess:
    out = tmp_path / "output"
    state = tmp_path / "state"
    job_dir = out / JOB
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "2026-10-10_06-28-18.md").write_text(content)
    env = dict(os.environ)
    env.update({
        "ADD_OUTPUT_DIR": str(out),
        "ADD_STATE_DIR": str(state),
        "ADD_REMINDER_TICKS": "999",   # a reminder must not fire inside a test
        "ADD_MAX_REMINDERS": "0",
    })
    return subprocess.run(["bash", str(SCRIPT)], env=env,
                          capture_output=True, text=True)


def test_a_price_finding_is_surfaced_once_then_quiet(tmp_path):
    """First tick: the finding is reported. Second tick (unchanged): silence."""
    r1 = _run(tmp_path, FINDING)
    assert r1.returncode == 0, r1.stderr
    assert "Price truth audit" in r1.stdout, r1.stdout
    assert "neuralwatt effective_usd_per_M" in r1.stdout, r1.stdout
    assert "openrouter:z-ai/glm-5.2 input" in r1.stdout, r1.stdout
    assert "belief-vs-truth violation(s)" not in r1.stdout, (
        "the volatile count line must not be in the fingerprint: " + r1.stdout)
    assert "our=2.210000" not in r1.stdout, (
        "volatile numbers must not reach the fingerprint: " + r1.stdout)

    r2 = _run(tmp_path, FINDING)
    assert r2.returncode == 0, r2.stderr
    assert r2.stdout.strip() == "", f"unchanged finding must be quiet:\n{r2.stdout}"


def test_a_new_lane_still_alerts(tmp_path):
    """The dedup must not swallow a CHANGE (a newly violating lane)."""
    _run(tmp_path, FINDING)
    r = _run(tmp_path, FINDING.replace(
        "[price-truth] 2 belief-vs-truth",
        "[price-truth] openrouter:deepseek/deepseek-v4-pro input: "
        "our=0.530000 vendor=0.948300\n[price-truth] 3 belief-vs-truth"))
    assert "deepseek/deepseek-v4-pro input" in r.stdout, r.stdout


def test_a_silent_audit_run_is_not_reported(tmp_path):
    """All lanes within tolerance -> the audit prints nothing -> digest silent."""
    r = _run(tmp_path, SILENT)
    assert r.returncode == 0, r.stderr
    assert "Price truth audit" not in r.stdout, r.stdout
