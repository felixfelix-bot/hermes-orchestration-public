#!/usr/bin/env python3
"""Tests for recurring-phantom acknowledgement + bulk-lane alert scoping.

Pinned behaviour (2026-10-29):

* A phantom is a rung we declare that the provider's own catalog does not
  serve. ``flat_router``'s live-catalog phantom guard already withholds such a
  rung from candidate selection, so the call does not reach a 4xx — the
  registry entry is simply wrong. Re-pinging it four times a day is noise.
* A phantom seen once still alerts (a one-off probe glitch must not silence a
  real defect); a phantom seen on consecutive runs is recorded ONCE in the
  ledger and then stays quiet; a phantom that disappears leaves the ledger so
  a recurrence alerts again.
* Bulk aggregator lanes (openrouter, deepinfra, routstr, routstrd, telnyx) list
  hundreds of models we deliberately do not carry: their "missing rungs" are
  report-only and must never appear in the ping.

Run:
  python3 -m pytest tests/test_catalog_drift_phantom_acks.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "engine" / "src"))

import catalog_drift_check as cdc  # noqa: E402


def _drift(phantoms=None, missing=None, ctx=None, tr=None) -> dict:
    return {
        "phantoms": phantoms or {},
        "missing_rungs": missing or {},
        "context_gaps": ctx or {},
        "translation_gaps": tr or {},
    }


# ── acknowledgement ledger ───────────────────────────────────────────────────

def test_first_sighting_still_alerts():
    remaining, newly, acks = cdc.apply_phantom_acks({"neuralwatt": ["gone"]}, {})
    assert remaining == {"neuralwatt": ["gone"]}
    assert newly == {}
    assert acks["neuralwatt/gone"]["runs"] == 1


def test_second_sighting_acknowledges_and_quiets():
    acks = {"neuralwatt/gone": {"runs": 1, "first_seen": "t0"}}
    remaining, newly, acks = cdc.apply_phantom_acks({"neuralwatt": ["gone"]}, acks)
    assert remaining == {}
    assert list(newly) == ["neuralwatt/gone"]
    assert acks["neuralwatt/gone"]["runs"] == 2

    # Third sighting: acknowledged already, so silence (no new ping).
    remaining, newly_again, acks = cdc.apply_phantom_acks({"neuralwatt": ["gone"]}, acks)
    assert remaining == {}
    assert newly_again == {}
    assert acks["neuralwatt/gone"]["runs"] == 3


def test_resolved_phantom_leaves_ledger():
    acks = {"neuralwatt/gone": {"runs": 7, "first_seen": "t0"}}
    remaining, newly, acks = cdc.apply_phantom_acks({}, acks)
    assert remaining == {}
    assert newly == {}
    assert acks == {}


def test_new_phantom_among_acknowledged_siblings_still_alerts():
    acks = {"neuralwatt/old": {"runs": 9, "first_seen": "t0"}}
    remaining, newly, _ = cdc.apply_phantom_acks(
        {"neuralwatt": ["old", "new"]}, acks)
    assert remaining == {"neuralwatt": ["new"]}
    assert newly == {}


# ── alert scoping ───────────────────────────────────────────────────────────

def test_bulk_aggregator_missing_rungs_never_ping():
    missing = {
        "routstr": [f"model-{i}" for i in range(420)],
        "routstrd": ["claude-opus-5.5"],
        "telnyx": ["GLM-5.3", "Kimi-K2.6"],
        "openrouter": [f"or-{i}" for i in range(3)],
    }
    msg, _ = cdc.build_alert(_drift(missing=missing), None)
    assert msg is not None
    assert "missing rungs" not in msg
    assert "routstr=420" in msg


def test_missing_rungs_never_ping_but_are_counted():
    missing = {
        "routstr": [f"model-{i}" for i in range(420)],
        "telnyx": ["GLM-5.3", "Kimi-K2.6"],
        "ours": ["glm-4.5", "glm-4.6"],
    }
    msg, sig = cdc.build_alert(_drift(missing=missing), None)
    assert msg is not None
    assert "missing rungs" not in msg
    assert "glm-4.5" not in msg          # no model names from supply-side drift
    assert "routstr=420" in msg and "ours=2" in msg
    assert "missing_rungs" not in sig     # churn cannot re-trigger a ping


def test_supply_churn_does_not_change_signature():
    _, sig_a = cdc.build_alert(_drift(missing={"routstr": ["a"]}), None)
    _, sig_b = cdc.build_alert(_drift(missing={"routstr": ["a", "b", "c"]}), None)
    assert sig_a == sig_b


def test_acknowledged_line_rendered_once():
    msg, sig = cdc.build_alert(
        _drift(phantoms={"neuralwatt": ["new-one"]}),
        None,
        acked={"neuralwatt/gone": {"runs": 2}},
    )
    assert msg is not None
    assert "acknowledged" in msg
    assert "neuralwatt/gone" in msg
    assert "neuralwatt PHANTOM" in msg
    assert "phantoms" in sig
