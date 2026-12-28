#!/usr/bin/env python3
"""Tests for the spatial_capability gate (production-side) in gate_engine.

The gate: on a scoped board (balloon/esp32-balloon-integration/proteomics), a
card that DECLARES a spatial artifact must have been produced on a spatial-
capable author lane. Shadow mode records the refusal without blocking; enforce
blocks. This closes the 2026-10-17 gap where spatial work was produced by a
text-only lane.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import gate_engine as ge  # noqa: E402

SPEC = {
    "tiers": {"code": {"enforce": "block", "require": ["spatial_capability"]}},
    "tag_tiers": {},
    "default_tier": "code",
    "families": {"deepseek": "deepseek", "gpt-": "openai"},
}


def _ev(**kw):
    return ge.evaluate("code", "", "deepseek/deepseek-v4-flash", SPEC, **kw)


def test_not_applicable_is_n_a():
    r = _ev(spatial_capability_applicable=False)
    assert "spatial_capability" not in r["missing"]
    assert "spatial_capability" not in r["passed"]


def test_ok_passes():
    r = _ev(spatial_capability_applicable=True, spatial_capability_ok=True,
            spatial_capability_shadow=False)
    assert "spatial_capability" in r["passed"]


def test_shadow_refusal_does_not_block():
    r = _ev(spatial_capability_applicable=True, spatial_capability_ok=False,
            spatial_capability_shadow=True)
    assert "spatial_capability" in r["passed"]
    assert "spatial_capability" not in r["missing"]


def test_enforce_refusal_blocks():
    r = _ev(spatial_capability_applicable=True, spatial_capability_ok=False,
            spatial_capability_shadow=False)
    assert "spatial_capability" in r["missing"]


POLICY_TEST = {
    "mode": "shadow",
    "scoped_boards": ["balloon", "proteomics"],
    "classes": {"spatial_required": {"axes": {"spatial": "basic", "vision": "basic"}},
                "non_spatial": {"axes": {}}},
    "default_class_when_triggered": "spatial_required",
}


def test_verdict_scoped_board_spatial_declaration():
    v = ge.spatial_capability_verdict(
        "balloon", "visual_artifact: fig.png", [], "deepseek/deepseek-v4-flash")
    # scoped board + trigger declaration -> applicable; a non-spatial lane fails
    assert v["applicable"] is True
    assert v["ok"] is False


def test_verdict_spatial_lane_ok():
    v = ge.spatial_capability_verdict(
        "balloon", "visual_artifact: fig.png", [], "tier/spatial-worker")
    assert v["applicable"] is True
    assert v["ok"] is True


def test_verdict_unscoped_board_inert():
    v = ge.spatial_capability_verdict(
        "tollgate-module-basic-go", "visual_artifact: fig.png", [],
        "deepseek/deepseek-v4-flash")
    assert v["applicable"] is False


def test_verdict_opt_out_inert():
    v = ge.spatial_capability_verdict(
        "balloon", "spatial_tag: none", [], "deepseek/deepseek-v4-flash")
    assert v["applicable"] is False


def test_verdict_waiver_passes():
    v = ge.spatial_capability_verdict(
        "balloon", "visual_artifact: fig.png\nspatial_capability_waiver: operator ok",
        [], "deepseek/deepseek-v4-flash")
    assert v["applicable"] is True
    assert v["ok"] is True
    assert "waived" in v["reason"]


def test_verdict_untagged_card_inert():
    """A card with no trigger tag and no visual_artifact is non_spatial."""
    v = ge.spatial_capability_verdict(
        "balloon", "just some prose about the board", [],
        "deepseek/deepseek-v4-flash")
    assert v["applicable"] is False


def test_waiver_requires_reason_and_ignores_fenced():
    assert ge.spatial_capability_waiver("spatial_capability_waiver: because") \
        == "because"
    assert ge.spatial_capability_waiver("spatial_capability_waiver:") is None
    assert ge.spatial_capability_waiver(
        "```\nspatial_capability_waiver: quoted example\n```") is None


def test_verdict_empty_class_axes_fails_closed(monkeypatch):
    """Review Q4: a scoped triggered card whose class has no configured floor
    must fail closed, not pass."""
    import spatial_capability as sc
    monkeypatch.setattr(sc, "load_policy", lambda *a, **k: {
        "mode": "enforce", "scoped_boards": ["balloon"],
        "classes": {"spatial_required": {"axes": {}}},
        "default_class_when_triggered": "spatial_required"})
    v = ge.spatial_capability_verdict(
        "balloon", "visual_artifact: f.png", [], "deepseek/deepseek-v4-flash")
    assert v["applicable"] is True
    assert v["ok"] is False



def test_verdict_missing_policy_on_scoped_board_fails_closed(monkeypatch):
    """Review R4: an unreadable policy on a scoped board must fail CLOSED, not
    disable the gate. The gates' spatial_decision_boards is the fallback scope."""
    import spatial_capability as sc
    monkeypatch.setattr(sc, "load_policy", lambda *a, **k: {})
    gates = {"spatial_decision_boards": ["balloon", "proteomics"]}
    v = ge.spatial_capability_verdict(
        "balloon", "visual_artifact: f.png", [], "deepseek/deepseek-v4-flash", gates)
    assert v["applicable"] is True
    assert v["ok"] is False


def test_verdict_missing_policy_unscoped_board_inert(monkeypatch):
    import spatial_capability as sc
    monkeypatch.setattr(sc, "load_policy", lambda *a, **k: {})
    gates = {"spatial_decision_boards": ["balloon"]}
    v = ge.spatial_capability_verdict(
        "tollgate-module-basic-go", "visual_artifact: f.png", [],
        "deepseek/deepseek-v4-flash", gates)
    assert v["applicable"] is False


def test_verdict_scope_is_union_of_policy_and_gates(monkeypatch):
    """Review R5: a board scoped by the gates fallback is audited even when the
    policy's own scoped_boards excludes it."""
    import spatial_capability as sc
    monkeypatch.setattr(sc, "load_policy", lambda *a, **k: {
        "mode": "enforce", "scoped_boards": ["other"],
        "classes": {"spatial_required": {"axes": {"spatial": "basic"}}},
        "default_class_when_triggered": "spatial_required"})
    gates = {"spatial_decision_boards": ["balloon"]}
    v = ge.spatial_capability_verdict(
        "balloon", "visual_artifact: f.png", [], "deepseek/deepseek-v4-flash", gates)
    assert v["applicable"] is True
    assert v["ok"] is False


def test_committed_policy_is_enforce():
    """Contract guard: the shipped policy MUST be in enforce, and the kill
    switch must hard-override it back to shadow. A silent revert to `shadow`
    would re-open the 2026-10-17 production gap."""
    import yaml
    import spatial_capability as sc
    policy = yaml.safe_load(
        (ROOT / "state" / "fleet" / "capability_routing.yaml").read_text())
    assert policy["mode"] == "enforce"
    # The kill switch is the one sanctioned way to force shadow back on.
    assert sc.mode(policy) == "enforce"
    assert sc.mode(policy, exists=True) == "shadow"
