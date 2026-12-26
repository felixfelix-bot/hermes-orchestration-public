#!/usr/bin/env python3
"""Contract tests: OpenAI Astra vision aux restored as config-as-code.

Operator directive 2026-10-15 (pr/astra-vision-aux-restore):
  * `auxiliary.vision` uses an ASTRA-FIRST tier (`tier/visual-consultant`:
    gpt-6-astra when deliverable, else cheap glm-4.6v) and is REPO-AUTHORITATIVE
    (configctl managed) so it cannot silently drift;
  * the code-tier `visual_review` gate can designate the astra reviewer
    (`worker-reviewer-openai.tasks` includes `visual_review`);
  * gpt-6-astra is selectable in the internal opencode catalog (fleet + T14 peer);
  * it stays OUT of the public `GET /v1/models` advertisement (internal-only).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import reviewer_assign as ra  # noqa: E402

VISION = {"provider": "zai", "model": "tier/visual-consultant",
          "base_url": "http://127.0.0.1:9099"}


def test_base_and_global_desired_config_pin_astra_first_vision():
    for rel in ("config/desired/base/config.yaml",
                "config/desired/manager/config.yaml"):
        doc = yaml.safe_load((ROOT / rel).read_text())
        assert doc["auxiliary"]["vision"] == VISION, rel


def test_configctl_manages_auxiliary_keys():
    mj = json.loads((ROOT / "config/policy/managed.json").read_text())
    assert "auxiliary.**" in mj["file_targets"]["manager.config"]["managed_keys"]
    assert "auxiliary.**" in mj["profile_config"]["managed_keys"]


def test_openai_reviewer_is_designated_for_visual_review():
    rfp = json.loads((ROOT / "state/fleet/review_family_priority.json").read_text())
    openai = next(p for p in rfp["profiles"] if p["profile"] == "worker-reviewer-openai")
    assert "spatial_review" in openai["tasks"]
    assert "visual_review" in openai["tasks"], (
        "the code-tier visual_review gate needs the astra reviewer designated")
    # and the selector actually picks it for that task
    assert ra.task_ok(openai, "visual_review") is True


def test_astra_in_internal_opencode_catalog_fleet_and_peer():
    doc = json.loads((ROOT / "state/opencode/opencode.json").read_text())
    assert "gpt-6-astra" in doc["provider"]["zaiproxy"]["models"]
    tpl = (ROOT / "roles/89-router-peer-client/templates/opencode.json.j2").read_text()
    assert "gpt-6-astra" in tpl


def test_astra_stays_out_of_public_advertised_models():
    # DOXED_PROVIDERS / ToS: openai_codex must NOT be in the /v1/models catalogue.
    zp = (ROOT / "scripts/engine/zai_proxy.py").read_text()
    # crude but sufficient: the advertised tuple must not carry a gpt/codex id
    start = zp.index("ADVERTISED_MODELS")
    block = zp[start:start + 4000]
    assert "gpt-6-astra" not in block and "codex" not in block.lower()
