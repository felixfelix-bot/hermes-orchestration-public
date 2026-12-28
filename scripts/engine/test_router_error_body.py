#!/usr/bin/env python3
"""Tests for the flat-router 503 body.

Regression target (2026-09-28, tollgate-module-basic-go): the body reported an
EMPTY `candidates_considered` list as "all providers exhausted (flat router)".
That is a CONFIGURATION state (no provider declares the model), not a capacity
one. Workers read the string as "the lanes are out of budget", concluded the
mandatory cross-family review was impossible, and asked the operator for
waivers — which permanently excuse the D-128 §4 gate. Measured proof that the
lanes were fine: glm-5.2/glm-5.3 and tencent/hy4-preview all answered HTTP 200
while qwen3.5:397b was the only genuinely dead id, with every candidate list
empty.

These tests pin the three distinguishable states so they can never be conflated
again.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import router_error_body as reb  # noqa: E402


def test_empty_candidate_list_is_reported_as_no_lane_not_exhaustion():
    body = reb.exhausted_error_body("qwen3.5:397b", [], [], [])
    assert body["error"] == reb.NO_CANDIDATE_LANE, body
    assert body["no_candidate_lane"] is True
    assert "exhausted" not in body["error"], (
        "an empty candidate list must never read as capacity exhaustion")


def test_declared_lanes_that_all_failed_is_exhaustion_not_no_lane():
    body = reb.exhausted_error_body(
        "glm-5.3", ["ours", "friend"], ["ours", "friend", "ollama_cloud"], [])
    assert body["error"] == reb.EXHAUSTED, body
    assert body["no_candidate_lane"] is False


def test_egress_degraded_wins_over_both_other_states():
    body = reb.exhausted_error_body("glm-5.3", ["ours"], ["ours"], [],
                                    egress_hint="dial tcp: no route to host")
    assert body["error"] == reb.EGRESS_DEGRADED, body
    assert body["hint"] == "dial tcp: no route to host"
    assert body["no_candidate_lane"] is False, (
        "an unreachable egress is neither exhaustion nor a missing lane")


def test_capacity_exhausted_semantics_are_unchanged_for_real_exhaustion():
    """K4: callers use this as the non-retryable signal. A real exhaustion must
    stay True so it is not silently retried forever."""
    assert reb.exhausted_error_body("glm-5.3", ["ours"], ["ours"], [])["capacity_exhausted"] is True


def test_capacity_exhausted_is_false_when_the_egress_itself_is_degraded():
    body = reb.exhausted_error_body("glm-5.3", ["ours"], ["ours"], [], egress_hint="x")
    assert body["capacity_exhausted"] is False


def test_candidate_evidence_is_preserved_verbatim():
    """The 503 must still self-explain which lanes were dialed vs skipped."""
    body = reb.exhausted_error_body(
        "glm-5.3", ["ours"], ["ours", "ollama_cloud"], ["opencode_go"],
        candidates_last_resort=["deepseek"])
    assert body["candidates_tried"] == ["ours"]
    assert body["candidates_considered"] == ["ours", "ollama_cloud"]
    assert body["candidates_skipped_undeliverable"] == ["opencode_go"]
    assert body["candidates_last_resort"] == ["deepseek"]
    assert body["model"] == "glm-5.3"


def test_optional_keys_are_absent_when_not_supplied():
    body = reb.exhausted_error_body("glm-5.3", ["ours"], ["ours"], [])
    assert "candidates_last_resort" not in body
    assert "hint" not in body
