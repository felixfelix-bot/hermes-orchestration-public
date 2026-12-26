#!/usr/bin/env python3
"""ADR-001/002: ticket classes (dependency chains) + card schema."""
from __future__ import annotations

import sys
from pathlib import Path

FLEET = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))

import ticket_class as tc  # noqa: E402


def test_class_name_deterministic_and_namespaced():
    a = tc.class_name("Tollgate v0.6.0 CI")
    b = tc.class_name("Tollgate v0.6.0 CI")
    assert a == b
    assert a.startswith("class:tollgate-v0-6-0-ci-")
    assert tc.class_name("Tollgate v0.6.0 CI", salt="x") != a


def test_class_name_empty_safe():
    assert tc.class_name("").startswith("class:chain-")


def test_envelope_sums_pressures_and_duration():
    cards = [
        {"predicted_cpu_pressure": 0.2, "predicted_memory_pressure": 0.1,
         "predicted_duration": 10},
        {"predicted_cpu_pressure": 0.3, "predicted_disk_pressure": 0.4,
         "predicted_duration": 5},
    ]
    env = tc.envelope(cards)
    assert abs(env["predicted_cpu_pressure"] - 0.5) < 1e-9
    assert abs(env["predicted_disk_pressure"] - 0.4) < 1e-9
    assert env["predicted_duration"] == 15
    assert env["members"] == 2


def test_fits_headroom_and_unlimited():
    env = {"predicted_cpu_pressure": 0.8, "predicted_memory_pressure": 0.1,
           "predicted_disk_pressure": 0.0, "predicted_gateway_pressure": 0.0,
           "predicted_llm_endpoint_pressure": 0.0, "predicted_duration": 60}
    # cpu 0.8 vs cap 0.9*0.9=0.81 → fits; vs cap 0.8 → 0.8>0.72 → no
    assert tc.fits(env, {"predicted_cpu_pressure": 0.9, "predicted_duration": 100}) is True
    assert tc.fits(env, {"predicted_cpu_pressure": 0.8}) is False
    # missing capacity keys are unlimited
    assert tc.fits(env, {}) is True


def test_validate_card_warns_not_blocks():
    warns = tc.validate_card({"urgency": "soon"})
    assert any("predicted_duration" in w for w in warns)
    assert any("class" in w for w in warns)
    ok = {f: 1 for f in tc.REQUIRED_FIELDS}
    ok["urgency"] = "now"
    assert tc.validate_card(ok) == []
    assert any("urgency" in w for w in tc.validate_card({**{f: 1 for f in tc.REQUIRED_FIELDS},
                                                         "urgency": "asap"}))


def test_needs_operator_urgency():
    assert tc.needs_operator_urgency({}) is True
    assert tc.needs_operator_urgency({"urgency": "unknown"}) is True
    assert tc.needs_operator_urgency({"urgency": "now"}) is False
