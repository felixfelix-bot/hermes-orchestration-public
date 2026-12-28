#!/usr/bin/env python3
"""Contract tests for the compaction config-as-code policy.

The compaction knobs are a rendered artifact of committed desired-state:
`config/desired/base/config.yaml` deep-merged UNDER each
`config/desired/profiles/<p>.delta.yaml` (configctl P1 file layer). These tests
pin the invariants that prevent the drift this plan removes:

  * a single base exists and every managed profile inherits from it;
  * the absolute `compression.threshold_tokens` trigger is present for every
    profile (this is what replaced the gateway-only worker `60`);
  * no profile carries a sub-floor `hygiene_hard_message_limit` scatter.

See docs/PLAN-compaction-governor-consolidation.md.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

# Upstream agent default (hermes_cli/config_defaults.py); the valve must never sit
# BELOW this by accident (that was the 2048-clobber bug).
VALVE_FLOOR = 5000


def _deep_merge(base, over):
    out = dict(base or {})
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _specs():
    managed = json.loads((ROOT / "config/policy/managed.json").read_text())
    pc = managed["profile_config"]
    base = yaml.safe_load((ROOT / pc["base"]).read_text()) or {}
    profiles = {}
    for f in sorted((ROOT / pc["deltas_dir"]).glob("*.delta.yaml")):
        d = yaml.safe_load(f.read_text()) or {}
        d.pop("profile", None)
        profiles[f.name[: -len(".delta.yaml")]] = _deep_merge(base, d)
    return pc, base, profiles


def test_compaction_policy_invariants():
    pc, base, profiles = _specs()
    assert (ROOT / pc["base"]).is_file(), "config/desired/base/config.yaml missing"
    assert profiles, "no profile deltas found"

    fails = []
    for name, r in profiles.items():
        comp = r.get("compression") or {}
        tokens = comp.get("threshold_tokens")
        if not isinstance(tokens, int) or tokens <= 0:
            fails.append(f"{name}: missing/non-int compression.threshold_tokens")
        valve = comp.get("hygiene_hard_message_limit")
        if not isinstance(valve, int) or valve < VALVE_FLOOR:
            fails.append(f"{name}: valve {valve!r} < {VALVE_FLOOR}")
        ctx = (r.get("model") or {}).get("context_length")
        if not isinstance(ctx, int) or ctx <= 0:
            fails.append(f"{name}: missing model.context_length")
    assert not fails, "compaction policy violations:\n  " + "\n  ".join(fails)


def test_no_delta_sets_a_bare_valve_scatter():
    """The 60/400/8192 per-profile valve scatter must stay gone: the valve is a
    base-level default, not a hand value on each delta."""
    pc = json.loads((ROOT / "config/policy/managed.json").read_text())["profile_config"]
    offenders = []
    for f in (ROOT / pc["deltas_dir"]).glob("*.delta.yaml"):
        if "hygiene_hard_message_limit" in f.read_text():
            offenders.append(f.name)
    assert not offenders, "valve re-added per-profile: " + ", ".join(offenders)


def test_gateway_config_is_declarative():
    """The gateway reads ~/.hermes/config.yaml (`_load_gateway_config`), so its
    compaction keys must be config-as-code (a `manager.config` file target) and
    not rely on the retired imperative writer. The adaptive `compression.threshold`
    must stay OUT of the file target (the governors own it)."""
    managed = json.loads((ROOT / "config/policy/managed.json").read_text())
    ft = (managed.get("file_targets") or {}).get("manager.config")
    assert ft, "manager.config file target missing"
    assert ft["live"] == "~/.hermes/config.yaml"
    assert ft["mode"] == "subset"
    assert "compression.threshold" not in ft["managed_keys"]
    doc = yaml.safe_load((ROOT / ft["desired"]).read_text()) or {}
    comp = doc.get("compression") or {}
    assert comp.get("hygiene_hard_message_limit", 0) >= VALVE_FLOOR
    assert comp.get("threshold_tokens") == 500000
    assert (doc.get("model") or {}).get("context_length") == 1048576


if __name__ == "__main__":
    test_compaction_policy_invariants()
    test_no_delta_sets_a_bare_valve_scatter()
    test_gateway_config_is_declarative()
    print("PASS compaction policy invariants")
