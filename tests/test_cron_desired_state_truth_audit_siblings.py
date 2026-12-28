#!/usr/bin/env python3
"""Ratchet: the sibling truth audits must stay declared as deliver=local.

t_a0fafc55 (follow-up to t_8e7e35d6 / PR #486, which pinned the price audit).
no_agent=True + deliver=origin is the documented quota-on-delivery bug
(docs/PLAN-cron-delivery-hardening-2026-10-09.md D1): a non-zero exit has to be
formatted by an LLM before it can be delivered, so an outage of the model API
replaces the finding with the delivery error.

`deliver` is only honoured from state/fleet/cron_desired_state.json (configctl
compares enabled/no_agent/script/schedule only, so the same key in
config/desired/cron/jobs.desired.json is inert). This file is the ratchet: if
someone re-declares one of these jobs off-box, or drops the entry, the live
converge stops correcting it and the finding goes back to arriving as a delivery
error -- with no test left to notice.

The price audit (2dc52d0519bc) is pinned by PR #486's own ratchet in
tests/test_apply_cron_desired_state.py and is deliberately not duplicated here,
so the two PRs do not have to edit the same test file.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = ROOT / "state" / "fleet" / "cron_desired_state.json"
ROLE_DEFAULTS = ROOT / "roles" / "53-truth-audits" / "defaults" / "main.yml"

# job id -> (name, script) for the audits this card fixes.
SIBLING_AUDITS = {
    "f81c3daa1669": ("truth-identity-audit", "model_identity_audit.py"),
    "f3a19aa19c19": ("truth-billing-audit", "billing_truth_audit.py"),
}


@pytest.mark.parametrize("job_id", sorted(SIBLING_AUDITS))
def test_shipped_state_pins_the_sibling_audits_to_local(job_id):
    name, script = SIBLING_AUDITS[job_id]
    entry = json.loads(SHIPPED.read_text())["jobs"][job_id]
    assert entry["deliver"] == "local", entry
    assert entry["no_agent"] is True, entry
    assert entry["script"] == script, entry
    assert entry["name"] == name, entry
    assert entry["schedule"] == {
        "f81c3daa1669": "23 6 * * *", "f3a19aa19c19": "33 6 * * *"}[job_id], entry
    assert entry.get("note"), "every declared deliver needs its reason recorded"


@pytest.mark.parametrize("job_id", sorted(SIBLING_AUDITS))
def test_shipped_entry_matches_what_role_53_registers(job_id):
    """The desired state and the registrar must agree on the job's identity.

    role 53 creates the job --script model_identity_audit.py --name
    truth-identity-audit; a divergence here would converge a *different* job
    than the one registered.
    """
    defaults = yaml.safe_load(ROLE_DEFAULTS.read_text())
    registered = {a["name"]: a["script"] for a in defaults["truth_audits"]}
    desired = json.loads(SHIPPED.read_text())["jobs"][job_id]
    assert registered[desired["name"]] == desired["script"]


def test_the_applier_carries_deliver_for_these_ids():
    """The converge must actually move the field the fix depends on.

    apply_cron_desired_state.py is the only applier that honours `deliver`; a
    regression there would leave the declaration inert (the exact failure mode
    the note in each entry warns about).
    """
    import importlib.util
    import sys
    spec = importlib.util.spec_from_file_location(
        "acds_siblings", ROOT / "scripts" / "fleet" / "apply_cron_desired_state.py")
    acds = importlib.util.module_from_spec(spec)
    sys.modules["acds_siblings"] = acds
    spec.loader.exec_module(acds)

    desired = json.loads(SHIPPED.read_text())
    live = {"jobs": [{"id": jid, "name": name, "script": script,
                      "no_agent": True, "enabled": True, "deliver": "origin",
                      "schedule": {"kind": "cron", "expr": sched,
                                   "display": sched}}
                     for jid, (name, script) in SIBLING_AUDITS.items()
                     for sched in [desired["jobs"][jid]["schedule"]]]}
    changes = acds.apply_desired(desired, live)
    moved = {c["id"]: c["diff"] for c in changes if c["action"] == "update"}
    for jid in SIBLING_AUDITS:
        assert moved.get(jid, {}).get("deliver") == "local", (jid, moved)
    # and a second pass is a no-op (idempotent converge)
    assert [c for c in acds.apply_desired(desired, live)
            if c["action"] == "update"] == []
