"""Tests for the math/data hard axes and capability policy (Phase 2)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "engine" / "src"))

import capability_candidates as cc  # noqa: E402
import task_capabilities as tc  # noqa: E402


def test_math_and_data_axes_exist():
    assert "math" in tc.LEVELS
    assert "data_analysis" in tc.LEVELS
    assert tc.LEVELS["math"] == ("none", "basic", "strong")
    assert tc.LEVELS["data_analysis"] == ("none", "basic", "strong")


def test_math_requirement_fails_closed_without_axis():
    req = tc.requirement_for("math")
    assert req.satisfied_by({"reasoning": "deep", "math": "basic"}) is True
    assert req.satisfied_by({"reasoning": "deep"}) is False
    assert req.satisfied_by({"reasoning": "deep", "math": "none"}) is False


def test_data_requirement():
    req = tc.requirement_for("data")
    good = {"data_analysis": "basic", "coding": "solid",
            "tool_use": "good", "context": "large"}
    assert req.satisfied_by(good) is True
    bad = dict(good, data_analysis="none")
    assert req.satisfied_by(bad) is False


def test_benchmark_mapping_reads_new_axes():
    cap = cc.capability_from_benchmark({
        "context_window": 1048576,
        "coding_class": "pro",
        "tool_use": "strong",
        "math": "basic",
        "data_analysis": "basic",
    })
    assert cap["math"] == "basic"
    assert cap["data_analysis"] == "basic"
    assert cap["context"] == "huge"


def test_capability_policy_file():
    data = yaml.safe_load((REPO / "state/fleet/capability_policy.yaml").read_text())
    assert "math" in data["hard_axes"]
    assert "data_analysis" in data["hard_axes"]
    assert "writing" in data["soft_axes"]
    assert data["unknown_policy"] == "exclude"
    # The policy is embedded in Kev state; it must be JSON-serializable.
    json.dumps(data)


def test_operator_priority_uses_urgency():
    assert tc.operator_priority("now") == 3
    assert tc.operator_priority("soon") == 2
    assert tc.operator_priority("defer") == 1
    assert tc.operator_priority("batch") == 0
    assert tc.operator_priority("urgent") == 4
    assert tc.operator_priority("critical") == 4


def test_operator_priority_numeric_fallback_is_not_urgent_by_default():
    # Kanban default 8 means normal, not urgent (the raw scale is 0..99).
    assert tc.operator_priority(None, 8) == 2
    assert tc.operator_priority(None, 3) == 1
    assert tc.operator_priority(None, 20) == 3
    assert tc.operator_priority(None, 85) == 4
    assert tc.operator_priority(None, 0) == 0


def test_operator_priority_urgency_beats_numeric():
    assert tc.operator_priority("now", 8) == 3
    assert tc.operator_priority("batch", 99) == 0
