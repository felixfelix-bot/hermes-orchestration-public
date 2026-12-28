#!/usr/bin/env python3
"""Tests for model_registry (Phase M1)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import model_registry as mr  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _fixture(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    _write(root / "state/fleet/model_tiers.yaml", """\
version: 1
client_hints:
  cheap: tier/alpha
  heavy: tier/review-red
usage_mix:
  enabled: true
  economy_pct: 20
  premium_pct: 5
tiers:
  tier/alpha:
    min_context: 1000
    candidates:
      - fam-blue/big
      - fam-red/mid
    fallback_model: fam-blue/big
  tier/review-red:
    candidates:
      - fam-red/mid
    fallback_model: fam-red/mid
""")
    _write(root / "state/fleet/model_benchmarks.yaml", """\
version: 1
models:
  fam-blue/big:
    context_window: 1000000
    coding_class: pro
    reported_as: [big-blue]
""")
    _write(root / "state/fleet/model_fallbacks.json",
           json.dumps({"fam-blue/big": ["fam-red/mid"]}))
    _write(root / "state/fleet/review_family_priority.json", json.dumps({
        "profiles": [
            {"profile": "worker-reviewer-red", "family": "red", "model": "fam-red/mid", "cost_rank": 1},
        ],
        "floor_extra": ["fam-green/small"],
    }))
    _write(root / "scripts/governance/gates.default.json", json.dumps({
        "families": {"fam-blue": "blue", "fam-red": "red", "fam-green": "green"},
    }))
    return root


def test_tier_accessors(tmp_path):
    reg = mr.Registry(_fixture(tmp_path))
    assert reg.tier_candidates("tier/alpha") == ["fam-blue/big", "fam-red/mid"]
    assert reg.fallback_model("tier/alpha") == "fam-blue/big"
    assert reg.tier_model("tier/alpha") == "fam-blue/big"
    # unknown tier -> None / []
    assert reg.fallback_model("tier/nope") is None
    assert reg.tier_candidates("tier/nope") == []


def test_fallback_model_falls_back_to_first_candidate(tmp_path):
    root = _fixture(tmp_path)
    _write(root / "state/fleet/model_tiers.yaml", """\
tiers:
  tier/x:
    candidates:
      - fam-red/mid
""")
    reg = mr.Registry(root)
    assert reg.fallback_model("tier/x") == "fam-red/mid"


def test_fallbacks_and_family(tmp_path):
    reg = mr.Registry(_fixture(tmp_path))
    assert reg.fallbacks("fam-blue/big") == ["fam-red/mid"]
    assert reg.fallbacks("nope") == []
    assert reg.family("fam-blue/big") == "blue"
    assert reg.family("vendor/fam-red/mid") == "red"
    assert reg.family("") == "unknown"


def test_reviewers_and_floor(tmp_path):
    reg = mr.Registry(_fixture(tmp_path))
    revs = reg.reviewers()
    assert revs and revs[0]["profile"] == "worker-reviewer-red"
    assert reg.reviewer_floor_extra() == ["fam-green/small"]


def test_recommended_dedupes_and_sources(tmp_path):
    reg = mr.Registry(_fixture(tmp_path))
    rec = {r["model"]: r["source"] for r in reg.recommended()}
    assert rec["fam-blue/big"].endswith("(fallback)")
    assert "fam-red/mid" in rec
    assert rec["fam-green/small"] == "reviewer floor_extra"
    # no duplicates
    models = [r["model"] for r in reg.recommended()]
    assert len(models) == len(set(models))


def test_benchmark_alias_lookup(tmp_path):
    reg = mr.Registry(_fixture(tmp_path))
    assert reg.benchmark("big-blue").get("coding_class") == "pro"


def test_real_registry_sane():
    reg = mr.Registry()
    tiers = reg.tiers()
    assert tiers, "model_tiers.yaml has no tiers"
    for t in tiers:
        assert reg.fallback_model(t), f"{t} has no fallback/candidate"
    rec = reg.recommended()
    assert rec, "recommended() is empty"
    assert reg.family("glm-5.3") == "zhipu"


def test_client_hint_tier(tmp_path):
    reg = mr.Registry(_fixture(tmp_path))
    assert reg.client_hint_tier("cheap") == "tier/alpha"
    assert reg.client_hint_tier("HEAVY") == "tier/review-red"
    assert reg.client_hint_tier("nonsense") is None
    assert reg.client_hint_tier(None) is None


def test_usage_mix_target(tmp_path):
    reg = mr.Registry(_fixture(tmp_path))
    t = reg.usage_mix_target()
    assert t["enabled"] is True and t["economy_pct"] == 20.0 and t["premium_pct"] == 5.0
    # default when absent
    root = tmp_path / "empty"
    _write(root / "state/fleet/model_tiers.yaml", "tiers: {}\n")
    assert mr.Registry(root).usage_mix_target()["enabled"] is False


def test_usage_mix_thresholds_pure():
    assert mr.usage_mix_thresholds([]) is None
    assert mr.usage_mix_thresholds([None, None]) is None
    out = mr.usage_mix_thresholds([1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
                                  economy_pct=10, premium_pct=10)
    assert out["samples"] == 10
    assert out["economy_max_hours"] == 2.0     # index int(10*0.10)=1
    assert out["premium_min_hours"] == 10.0    # index int(10*0.90)=9


def test_real_registry_client_hints():
    reg = mr.Registry()
    # the ported hint vocabulary is present and maps to real tiers
    assert reg.client_hint_tier("cheap") in reg.tiers()
    assert reg.client_hint_tier("reasoning") in reg.tiers()

