#!/usr/bin/env python3
"""Contract tests for roles/53-truth-audits (PLAN Layer 2, F1/F3/F5).

Asserts the parts the operator asked to be *infrastructure*, not prose: the
three audit scripts + their canonical state files are installed from THIS repo
into both homes the scheduler can resolve from, and the crons are registered
idempotently via ensure_cron.py, as no_agent (zero-token) jobs delivered to the
operator (never `local`).
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "53-truth-audits"
FLEET = ROOT / "scripts" / "fleet"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS_TXT = (ROLE / "tasks" / "main.yml").read_text()
TASKS = yaml.safe_load(TASKS_TXT)
FLAT = TASKS_TXT.replace("\n", " ")

AUDITS = ["price_truth_audit.py", "model_identity_audit.py", "billing_truth_audit.py"]


def test_role_layout():
    assert (ROLE / "defaults" / "main.yml").is_file()
    assert (ROLE / "tasks" / "main.yml").is_file()


@pytest.mark.parametrize("name", AUDITS)
def test_audit_script_exists(name):
    assert (FLEET / name).is_file(), f"missing scripts/fleet/{name}"


def test_every_audit_is_installed_into_both_homes():
    for name in AUDITS:
        # one copy task per home, per script
        assert f"/scripts/{name}" in TASKS_TXT or "{{ item }}" in FLAT
    # both homes are named as destinations
    assert "{{ hermes_home }}/scripts" in FLAT
    assert "{{ cron_hermes_home }}/scripts" in FLAT


def test_state_files_are_installed():
    files = DEFAULTS["truth_audit_state_files"]
    assert "vendor_truth_sources.json" in files
    assert "billing_truth_baseline.json" in files
    for f in files:
        assert (ROOT / "state" / "fleet" / f).is_file()
    # installed into both homes' state/fleet (loop over the templated item)
    assert "{{ hermes_home }}/state/fleet/{{ item }}" in FLAT
    assert "{{ cron_hermes_home }}/state/fleet/{{ item }}" in FLAT


def test_crons_registered_idempotently_via_ensure_cron():
    assert "ensure_cron.py" in FLAT
    assert "--create-if-missing" in FLAT
    assert "loop: \"{{ truth_audits }}\"" in FLAT
    names = [a["name"] for a in DEFAULTS["truth_audits"]]
    scripts = [a["script"] for a in DEFAULTS["truth_audits"]]
    assert names == ["truth-price-audit", "truth-identity-audit", "truth-billing-audit"]
    assert sorted(scripts) == sorted(AUDITS)


def test_crons_are_no_agent_and_never_deliver_local():
    # ensure_cron.py always creates with --no-agent; the role must not pass a
    # local delivery (PLAN §2.5: monitors deliver to the operator).
    assert DEFAULTS["truth_audit_deliver"] != "local"
    assert "--deliver {{ truth_audit_deliver }}" in FLAT
    assert "--deliver local" not in FLAT
    assert "--no-check" not in FLAT


# ── install-path coverage (t_audit_claim_path) ──────────────────────────────
# The 2026-10-12 defect: the role installed the audit scripts into TWO homes
# ({{ hermes_home }}/scripts and {{ cron_hermes_home }}/scripts) but NOT into
# {{ hermes_home }}/profiles/manager/scripts, which is where the manager-profile
# scheduler resolves a relative `script:` name for the job that OWNS the cron.
# On node-a the two vars DIVERGE (hermes_home=~/.hermes,
# cron_hermes_home=~/.hermes/profiles/manager), so the role guaranteed a copy in
# a home the scheduler never reads, and job 2dc52d0519bc (truth-price-audit) ran
# a stale hand-installed Oct-10 copy with ZERO or_model_rates references — i.e.
# the audit silently stopped checking the or_model_rates.json claim file.
#
# This is a STATIC read of the role YAML (hermetic; no ansible run) asserting the
# profile scripts dir is now a declared copy destination.


def test_role_defines_the_profile_scripts_dir_var():
    """The owning-profile scripts dir must be a named, derived default."""
    assert "truth_audit_profile_scripts_dir" in DEFAULTS, (
        "role 53 must declare truth_audit_profile_scripts_dir so the install "
        "target is explicit rather than hand-installed")
    value = DEFAULTS["truth_audit_profile_scripts_dir"]
    assert value == "{{ hermes_home }}/profiles/manager/scripts", value


def test_audit_scripts_installed_into_the_profile_scripts_dir():
    """The scheduler resolves a relative `script:` under the home that OWNS the
    job, so the audits MUST land in the profile scripts dir too."""
    assert "{{ truth_audit_profile_scripts_dir }}/{{ item }}" in FLAT, (
        "no copy task targets {{ truth_audit_profile_scripts_dir }}/{{ item }} "
        "— the manager-profile scheduler would run a stale copy")
    assert "{{ truth_audit_profile_scripts_dir }}" in FLAT


def test_profile_scripts_dir_copy_loops_the_same_audit_list():
    """Same loop as the other homes: one destination per audit, no divergence."""
    dests = []
    for task in TASKS:
        if not isinstance(task, dict):
            continue
        copy = task.get("ansible.builtin.copy") or task.get("copy")
        if not isinstance(copy, dict):
            continue
        dest = copy.get("dest", "")
        if isinstance(dest, str) and "truth_audit_profile_scripts_dir" in dest:
            dests.append(task.get("loop", ""))
    assert dests, "no copy task writes into the profile scripts dir"
    assert all("truth_audits" in str(d) for d in dests), dests


def test_profile_scripts_dir_copy_is_not_force_disabled():
    """copy overwrites by default — a `force: false` would leave the stale
    Oct-10 copy in place forever (the role must be self-healing)."""
    for task in TASKS:
        if not isinstance(task, dict):
            continue
        copy = task.get("ansible.builtin.copy") or task.get("copy")
        if not isinstance(copy, dict):
            continue
        dest = str(copy.get("dest", ""))
        if "truth_audit_profile_scripts_dir" in dest:
            assert "force" not in copy, (
                "force: is set on the profile-scripts-dir copy task; the stale "
                "copy must be overwritten")


def test_profile_scripts_dir_is_ensured_to_exist():
    """The dir task must include the profile scripts dir, else the copy lands
    nowhere on a fresh machine."""
    assert "{{ truth_audit_profile_scripts_dir }}" in FLAT


def test_role_defines_a_cron_hermes_home_fallback():
    """The manager play (playbook.yml, hosts: managers -> localhost) has NO
    cron_hermes_home (it is a per-host [fleet] var). An undefined var in task
    args is NOT swallowed by `failed_when: false` — it aborts the play, so the
    role installed nothing and the cron kept running a stale hand copy. The role
    must therefore carry its own fallback (role defaults are lowest precedence,
    so a real inventory value still wins)."""
    assert "cron_hermes_home" in DEFAULTS, (
        "role 53 references {{ cron_hermes_home }} in its task args but declares "
        "no fallback default — the managers/localhost play aborts and installs "
        "nothing")
    assert DEFAULTS["cron_hermes_home"] == "{{ hermes_home }}/profiles/manager", (
        DEFAULTS["cron_hermes_home"])


def test_role_is_wired_into_the_governance_playbook():
    pb = yaml.safe_load((ROOT / "playbook-governance.yml").read_text())
    roles = pb[0]["roles"]
    assert "53-truth-audits" in roles
