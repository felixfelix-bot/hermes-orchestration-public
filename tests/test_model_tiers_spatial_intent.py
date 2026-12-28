"""D-128 tier intent guard (operator 2026-10-18/19).

Pins the three decisions that are easy to silently undo:

1. tier/coding-worker stays on the METERED lanes (`resolution: listed`, no
   gpt-*): spatial work is not routed there to dodge cost, and the spatial
   gate + enforcer is the guard.
2. The spatial tiers are Astra-first with the DECLARED id only. The
   `gpt-6-astra-pro` phantom 503s with a strict request ("no lane declares
   this model") and is not a tier candidate anywhere.
3. tier/review-glm is GLM-only — the cross-family reviewer pool must never be
   relabelled or served by another family.
"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
TIERS = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())["tiers"]

SPATIAL_TIERS = (
    "tier/review-spatial",
    "tier/vision-plot",
    "tier/schematic-review",
    "tier/spatial-worker",
    "tier/visual-consultant",
)


def test_coding_worker_stays_on_metered_lanes():
    tier = TIERS["tier/coding-worker"]
    # 2026-11-08 operator update: quality_cost replaces `listed`, but the
    # candidate list remains metered and no gpt/spatial fallback is permitted.
    assert tier["resolution"] == "quality_cost", (
        "quality_cost may only replace on strict better+cheaper dominance")
    assert not any(c.startswith("gpt-") for c in tier["candidates"]), tier["candidates"]
    assert "glm-4.6v" not in tier["candidates"], "vision fallback is not a coding lane"
    assert "gpt-6-astra" not in tier["candidates"]


def test_spatial_tiers_are_astra_first_declared_id_only():
    for name in SPATIAL_TIERS:
        tier = TIERS[name]
        assert tier["resolution"] == "listed", name
        assert tier["candidates"][0] == "gpt-6-astra", (name, tier["candidates"])
        assert tier["fallback_model"] == "gpt-6-astra", name
        assert all("astra-pro" not in c for c in tier["candidates"]), name


def test_astra_pro_is_not_a_candidate_anywhere():
    for name, tier in TIERS.items():
        assert "gpt-6-astra-pro" not in tier.get("candidates", []), name


def test_review_glm_is_glm_only():
    cands = TIERS["tier/review-glm"]["candidates"]
    assert cands
    assert all(c.startswith("glm-") for c in cands), cands
    assert not any(c.startswith("gpt-") for c in cands), cands
