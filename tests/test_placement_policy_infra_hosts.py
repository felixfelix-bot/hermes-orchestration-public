#!/usr/bin/env python3
"""Tests for the infrastructure-host dispatch exclusion (2026-10-12).

The Signal gateway moved from `node-a` to the physical node `node-f`, and
`node-a` became the FIPS proxy leader (the credential/data holder that must
stay responsive). Both are **infrastructure hosts**: batch work must never be
placed on them, or the proxy can be starved and the whole fleet loses inference.

Run: python3 -m pytest tests/test_placement_policy_infra_hosts.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import placement_policy as pp  # noqa: E402

POLICY = json.loads(
    (ROOT / "state" / "fleet" / "placement_policy.json").read_text()
)


def _policy(**over) -> dict:
    base = {
        "gateway_hosts": ["node-f"],
        "infra_hosts": ["node-a"],
        "scopes": ["kanban_worker", "ansible_deploy", "build"],
    }
    base.update(over)
    return base


# ── predicate behaviour ──────────────────────────────────────────────────────

def test_infra_host_is_recognized():
    pol = _policy()
    assert pp.is_infra_host("node-a", pol) is True
    assert pp.is_infra_host("node-f", pol) is False
    assert pp.is_infra_host(None, pol) is False


def test_gateway_or_infra_hosts_are_all_batch_excluded():
    pol = _policy()
    # the Signal gateway (node-f) and the proxy leader (node-a) are both excluded
    assert pp.is_gateway_host("node-f", pol) is True
    assert pp.is_gateway_host("node-a", pol) is True
    assert pp.batch_eligible("node-f", pol) is False
    assert pp.batch_eligible("node-a", pol) is False
    # a plain worker stays eligible
    assert pp.batch_eligible("node-e", pol) is True


def test_select_never_returns_an_infra_host():
    pol = _policy()
    cands = [{"node": "node-a", "headroom_score": 0.99},
             {"node": "node-f", "headroom_score": 0.98},
             {"node": "node-e", "headroom_score": 0.40}]
    assert pp.select_node(cands, pol) == "node-e"
    assert pp.select_node([c for c in cands if c["node"] != "node-e"], pol) is None


def test_infra_hosts_absent_is_back_compatible():
    pol = {"gateway_hosts": ["node-f"], "scopes": ["kanban_worker"]}
    assert pp.is_infra_host("node-a", pol) is False
    assert pp.batch_eligible("node-a", pol) is True


def test_infra_host_can_be_opted_back_in():
    pol = _policy(gateway_host_batch_eligible=True)
    assert pp.batch_eligible("node-a", pol) is True


# ── config-as-code drift guards ──────────────────────────────────────────────

def test_config_marks_gateway_and_proxy_leader_as_infra():
    # The current Signal gateway (node-f) lives in gateway_hosts; the FIPS proxy
    # leader (node-a) lives in infra_hosts. Both excluded, batch opt-in false.
    assert "node-f" in POLICY["gateway_hosts"]
    assert "node-a" in POLICY.get("infra_hosts", [])
    assert POLICY.get("gateway_host_batch_eligible", False) is False


def test_config_leader_matches_router_pin():
    # The proxy leader in the placement policy must match the router.json pin,
    # or the fleet would exclude the wrong node from batch work.
    router = json.loads((ROOT / "state" / "fleet" / "router.json").read_text())
    leader = router.get("active") or router.get("leader_pin")
    assert leader
    assert leader in POLICY.get("infra_hosts", [])
