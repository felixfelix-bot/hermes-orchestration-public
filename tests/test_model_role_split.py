"""Worker/reviewer model split: premium stays on visual + gate lanes.

The 2026-10-29 burn routed ordinary coding/review cards onto gpt-5.6-terra.
Two independent layers now prevent that:

  * runtime: kev_model_policy filters PREMIUM_MODELS from non-visual work and
    low-confidence labels fall back to the deterministic classifier;
  * config: the worker tiers no longer list premium models at all. Only the
    manager-premium and visual/schematic/review tiers do.

Reviewers are a different role entirely: role 14 pins each reviewer profile to
a `tier/review-*` family lane (or a cheap concrete review lane), and
review_router launches that profile. It must never inherit the worker's
`model_override`.

This test is the regression contract for both halves.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
TIERS = REPO / "state" / "fleet" / "model_tiers.yaml"
ROLE14 = REPO / "roles" / "14-reviewer-pool" / "tasks" / "main.yml"
REVIEW_ROUTER = REPO / "state" / "manager" / "scripts" / "review_router.py"

PREMIUM = {"gpt-5.6-terra", "gpt-5.5", "gpt-6-astra", "kimi-k3.1"}
WORKER_TIERS = {
    "tier/worker-heavy",
    "tier/coding-worker",
    "tier/consultant",
    "tier/delegation",
}
VISUAL_TIERS = {
    "tier/manager-premium",
    "tier/review-spatial",
    "tier/schematic-review",
    "tier/spatial-worker",
    "tier/vision-plot",
    "tier/visual-consultant",
}


def _tiers() -> dict:
    return yaml.safe_load(TIERS.read_text(encoding="utf-8"))["tiers"]


def test_worker_tiers_do_not_list_premium_models():
    tiers = _tiers()
    for name in WORKER_TIERS:
        spec = tiers.get(name) or {}
        models = set(spec.get("candidates") or []) | {spec.get("fallback_model")}
        leaked = models & PREMIUM
        assert not leaked, f"{name} still lists premium model(s): {sorted(leaked)}"


def test_visual_and_gate_tiers_keep_their_premium_models():
    tiers = _tiers()
    spatial = set(tiers["tier/schematic-review"].get("candidates") or [])
    assert "gpt-6-astra" in spatial
    assert "gpt-5.6-terra" in spatial
    review = set(tiers["tier/review-spatial"].get("candidates") or [])
    assert "gpt-6-astra" in review


def test_reviewer_profiles_pin_review_lanes_not_worker_models():
    role = yaml.safe_load(ROLE14.read_text(encoding="utf-8"))
    pins = []
    for task in role:
        if not isinstance(task, dict):
            continue
        if str(task.get("name", "")).startswith("Pin reviewer family tiers"):
            for item in (task.get("loop") or []):
                if isinstance(item, dict) and item.get("model"):
                    pins.append(str(item["model"]))
    assert pins, "role 14 reviewer pins not found"
    for model in pins:
        assert model.startswith("tier/review-") or model in {
            "deepseek-flash", "kimi-k2.7-code",
        }, f"reviewer profile uses a non-review model: {model}"
        assert model not in PREMIUM, f"reviewer pin must be a family lane: {model}"


def test_review_router_never_uses_card_worker_override():
    src = REVIEW_ROUTER.read_text(encoding="utf-8")
    assert "model_override" not in src, (
        "review_router must resolve the reviewer's own pinned model; inheriting "
        "a card model_override would let a worker model leak into the gate")
    # The spawn command must carry the reviewer profile and its model.
    assert 'hermes -p {rev} -m {model}' in src


def test_deprecated_manager_min_is_a_fleet3_alias_not_a_separate_tier():
    tiers = _tiers()
    legacy = tiers.get("tier/manager-min") or {}
    floor = tiers["tier/fleet-3"]
    assert legacy.get("deprecated") is True
    assert legacy.get("alias_of") == "tier/fleet-3"
    for key in ("resolution", "min_context", "min_coding_class",
                "min_tool_use", "max_empty_rate", "min_reasoning",
                "fallback_policy", "candidates", "fallback_model"):
        assert legacy[key] == floor[key], key
