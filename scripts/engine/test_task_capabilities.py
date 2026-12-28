#!/usr/bin/env python3
"""Task↔capability taxonomy and the cross-family review gate."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE / "src") not in sys.path:
    sys.path.insert(0, str(HERE / "src"))

import task_capabilities as tc  # noqa: E402


def test_level_ordering():
    assert tc.level_at_least("spatial", "strong", "basic")
    assert not tc.level_at_least("spatial", "basic", "strong")
    assert not tc.level_at_least("spatial", "nonsense", "basic")
    assert not tc.level_at_least("no_such_axis", "strong", "basic")


def test_plotting_requires_chart_and_spatial():
    req = tc.requirement_for("plotting")
    text_only = {"coding": "pro", "chart": "none", "spatial": "none", "vision": "none"}
    assert not req.satisfied_by(text_only)
    capable = {"coding": "solid", "chart": "strong", "spatial": "basic", "vision": "basic"}
    assert req.satisfied_by(capable)


def test_schematic_review_needs_strong_spatial_and_vision():
    req = tc.requirement_for("schematic_review")
    mid = {"schematic": "strong", "spatial": "basic", "vision": "strong",
           "reasoning": "deep", "coding": "solid"}
    assert not req.satisfied_by(mid)
    strong = dict(mid, spatial="strong")
    assert req.satisfied_by(strong)


def test_unknown_axis_is_fail_closed():
    # A model that declares nothing must not pass any non-empty floor.
    assert not tc.requirement_for("plotting").satisfied_by({})


def test_general_has_no_floor():
    assert tc.requirement_for("general").satisfied_by({})
    assert tc.requirement_for("does-not-exist").satisfied_by({})  # -> general


def test_family_detection():
    assert tc.family_of("gpt-5.6-terra") == "openai"
    assert tc.family_of("claude-opus-5") == "anthropic"
    assert tc.family_of("glm-5.3") == "zai"
    assert tc.family_of("kimi-k3") == "moonshot"
    assert tc.family_of("deepseek/deepseek-flash") == "deepseek"
    assert tc.family_of("some-local-model").startswith("unknown:")


def test_review_pair_gate():
    assert tc.review_pair_ok("gpt-5.5", "claude-opus-5") is True
    assert tc.review_pair_ok("glm-5.3", "glm-5.2") is False      # same family
    assert tc.review_pair_ok("gpt-5.5", "gpt-5.6-luna") is False
    # two DIFFERENT unknown models are independent; identical unknowns are not
    assert tc.review_pair_ok("foo-a", "foo-b") is True
    assert tc.review_pair_ok("foo-a", "foo-a") is False


def test_select_capable_models_filters_by_floor():
    models = {
        "gpt-5.5": {"coding": "pro", "tool_use": "strong", "context": "huge",
                    "reasoning": "deep", "vision": "basic", "spatial": "basic",
                    "chart": "strong", "schematic": "basic"},
        "deepseek-flash": {"coding": "pro", "tool_use": "strong", "context": "huge",
                           "reasoning": "deep"},   # no vision/chart axes declared
        "glm-4.6v": {"coding": "solid", "tool_use": "good", "context": "large",
                     "vision": "strong", "spatial": "basic"},  # no chart
    }
    assert tc.select_capable_models("general", models) == ["gpt-5.5", "deepseek-flash", "glm-4.6v"]
    plotting = tc.select_capable_models("plotting", models)
    assert "gpt-5.5" in plotting
    assert "deepseek-flash" not in plotting      # chart floor unmet
    assert "glm-4.6v" not in plotting            # chart floor unmet
    assert tc.select_capable_models("schematic_review", models) == []  # none strong enough


def test_select_capable_models_respects_priority_order():
    models = {"a": {"coding": "solid", "tool_use": "good", "context": "large"},
              "b": {"coding": "pro", "tool_use": "strong", "context": "huge"}}
    assert tc.select_capable_models("coding", models, order=["b", "a"]) == ["b", "a"]
    assert tc.select_capable_models("coding", models, order=["a", "b"]) == ["a", "b"]
