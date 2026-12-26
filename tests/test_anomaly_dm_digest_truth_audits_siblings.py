#!/usr/bin/env python3
"""anomaly-dm-digest must CARRY the sibling truth audits' findings.

Why this exists: jobs f81c3daa1669 (truth-identity-audit) and f3a19aa19c19
(truth-billing-audit) are flipped to deliver=local by the same 2026-10-09
cron-delivery hardening that moved truth-price-audit (2dc52d0519bc, PR #486) --
a no_agent job delivering off-box needs an LLM to format a failure before it can
be delivered, so a quota outage replaces the finding with the delivery error.
The digest (8e86d71c50e6, every 30m, Signal DM) is now each job's reader.
Making a job local WITHOUT adding it here would not fix it, it would silence it
-- so this test pins the coverage for BOTH sibling jobs.

The readers are deliberately keyword-free (get_latest_raw): a monitor that is
SILENT ON SUCCESS has "any output = a finding", and the generic
anomaly|critical|error|fail|down|... grep drops both audits' findings --
"[identity] A-resolvable ..." and "[billing] ... CHANGED: ..." match none of
those words. The digest is edge-triggered: a first-time finding is NEVER
silenced, an unchanged finding set stays quiet, and recovery prints once.

The summaries drop the volatile counts ("N identity violation(s)", "N core
key(s)") on purpose: a field that moves every tick in the fingerprint is exactly
the 2026-09-21 dedup bug (a count changing 30->31 re-alerted every tick).
Identity = the SET of offending ids / changed keys; the numbers stay in the log
file the digest links.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "state" / "manager" / "scripts" / "anomaly-dm-digest.sh"
IDENTITY_JOB = "f81c3daa1669"
BILLING_JOB = "f3a19aa19c19"

IDENTITY_FINDING = """# Cron Job: truth-identity-audit

**Job ID:** f81c3daa1669
**Run Time:** 2026-10-10 06:23:18
**Mode:** no_agent (script)

---

[identity] A-resolvable tier:cheap:candidate deepseek/deepseek-v4-ghost -> deepseek/deepseek-v4-ghost: absent from every provider model list (canonical='deepseek/deepseek-v4-ghost')
[identity] C-not-retired alias:target deepseek-v4-flash -> deepseek/deepseek-v4-flash: resolves to RETIRED tag 'deepseek/deepseek-v4-flash' (vendor has withdrawn it)
[identity] 2 identity violation(s)
"""

BILLING_FINDING = """# Cron Job: truth-billing-audit

**Job ID:** f3a19aa19c19
**Run Time:** 2026-10-10 06:33:18
**Mode:** no_agent (script)

---

[billing] neuralwatt billing_mode CHANGED: 'energy' -> 'token'
[billing] neuralwatt kwh_included CHANGED: 13.3333 -> 20.0
[billing] vendor billing plan/quota changed on neuralwatt (2 core key(s)) - re-price the lane
"""

IDENTITY_SILENT = """# Cron Job: truth-identity-audit

**Job ID:** f81c3daa1669
**Run Time:** 2026-10-10 06:23:18
**Mode:** no_agent (script)
**Status:** silent (empty output)
"""

BILLING_SILENT = """# Cron Job: truth-billing-audit

**Job ID:** f3a19aa19c19
**Run Time:** 2026-10-10 06:33:18
**Mode:** no_agent (script)
**Status:** silent (empty output)
"""


def _run(tmp_path: Path, **contents: str) -> subprocess.CompletedProcess:
    """contents: JOB_ID -> the cron output .md to place as that job's latest."""
    out = tmp_path / "output"
    state = tmp_path / "state"
    for job_id, content in contents.items():
        job_dir = out / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "2026-10-10_06-23-18.md").write_text(content)
    env = dict(os.environ)
    env.update({
        "ADD_OUTPUT_DIR": str(out),
        "ADD_STATE_DIR": str(state),
        "ADD_REMINDER_TICKS": "999",   # a reminder must not fire inside a test
        "ADD_MAX_REMINDERS": "0",
    })
    return subprocess.run(["bash", str(SCRIPT)], env=env,
                          capture_output=True, text=True)


def test_an_identity_finding_is_surfaced_once_then_quiet(tmp_path):
    """First tick: the finding is reported. Second tick (unchanged): silence.

    The finding lines contain none of the generic anomaly keywords -- that is
    why the reader is raw. If someone "simplifies" it back onto
    get_latest_content, this test goes red.
    """
    r1 = _run(tmp_path, **{IDENTITY_JOB: IDENTITY_FINDING})
    assert r1.returncode == 0, r1.stderr
    assert "Identity truth audit" in r1.stdout, r1.stdout
    assert "deepseek/deepseek-v4-ghost" in r1.stdout, r1.stdout
    assert "deepseek-v4-flash" in r1.stdout, r1.stdout
    assert "identity violation(s)" not in r1.stdout, (
        "the volatile count line must not be in the fingerprint: " + r1.stdout)

    r2 = _run(tmp_path, **{IDENTITY_JOB: IDENTITY_FINDING})
    assert r2.returncode == 0, r2.stderr
    assert r2.stdout.strip() == "", f"unchanged finding must be quiet:\n{r2.stdout}"


def test_a_billing_finding_is_surfaced_once_then_quiet(tmp_path):
    r1 = _run(tmp_path, **{BILLING_JOB: BILLING_FINDING})
    assert r1.returncode == 0, r1.stderr
    assert "Billing truth audit" in r1.stdout, r1.stdout
    assert "billing_mode CHANGED" in r1.stdout, r1.stdout
    assert "kwh_included CHANGED" in r1.stdout, r1.stdout
    assert "2 core key(s)" not in r1.stdout, (
        "the volatile count must not be in the fingerprint: " + r1.stdout)
    assert "core key(s) changed" in r1.stdout, r1.stdout

    r2 = _run(tmp_path, **{BILLING_JOB: BILLING_FINDING})
    assert r2.returncode == 0, r2.stderr
    assert r2.stdout.strip() == "", f"unchanged finding must be quiet:\n{r2.stdout}"


def test_both_sibling_findings_are_carried_together(tmp_path):
    r = _run(tmp_path, **{IDENTITY_JOB: IDENTITY_FINDING,
                          BILLING_JOB: BILLING_FINDING})
    assert r.returncode == 0, r.stderr
    assert "Identity truth audit" in r.stdout, r.stdout
    assert "Billing truth audit" in r.stdout, r.stdout


def test_a_new_changed_key_still_alerts(tmp_path):
    """The dedup must not swallow a CHANGE (a newly changed core key)."""
    _run(tmp_path, **{BILLING_JOB: BILLING_FINDING})
    r = _run(tmp_path, **{BILLING_JOB: BILLING_FINDING.replace(
        "[billing] vendor billing plan/quota changed",
        "[billing] neuralwatt overage_rate_usd_per_kwh CHANGED: 10.0 -> 25.0\n"
        "[billing] vendor billing plan/quota changed")})
    assert "overage_rate_usd_per_kwh CHANGED" in r.stdout, r.stdout


def test_silent_audit_runs_are_not_reported(tmp_path):
    """All invariants hold -> both audits print nothing -> digest silent."""
    r = _run(tmp_path, **{IDENTITY_JOB: IDENTITY_SILENT,
                          BILLING_JOB: BILLING_SILENT})
    assert r.returncode == 0, r.stderr
    assert "Identity truth audit" not in r.stdout, r.stdout
    assert "Billing truth audit" not in r.stdout, r.stdout
