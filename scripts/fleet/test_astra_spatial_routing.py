#!/usr/bin/env python3
"""RED-first contract: balloon + proteomics route to the OpenAI Astra reviewer.

2026-10-16: the balloon (circuit-board) and proteomics (biochemistry) review
targets must declare `review_task: spatial_review` so the detector sets
`REVIEW_TASK` and `reviewer_assign` DESIGNATES the OpenAI reviewer
(`worker-reviewer-openai` -> tier/review-spatial -> gpt-6-astra), which has the
spatial-reasoning capability the operator wants for this work.

Also pins the source-of-truth config wiring: the proteomics board maps to the
proteomics-pipeline repo, and the balloon board is no longer no_llm_dispatch.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
FLEET = REPO / "scripts" / "fleet"


def _load(name: str, filename: str):
    sys.path.insert(0, str(FLEET))
    spec = importlib.util.spec_from_file_location(name, FLEET / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _targets() -> dict:
    return json.loads((REPO / "state" / "fleet" / "review_targets.json").read_text())["targets"]


def test_balloon_and_proteomics_declare_spatial_review():
    t = _targets()
    for slug in ("balloon-fresh", "proteomics-pipeline"):
        assert slug in t, slug
        assert t[slug]["review_task"] == "spatial_review", t[slug]


def test_proteomics_target_boards_and_repo():
    t = _targets()["proteomics-pipeline"]
    assert t["github"] == "example-user/proteomics-pipeline", t
    assert t["review_board"] == "proteomics", t
    assert t["fix_board"] == "proteomics", t
    assert t["review_class"] == "risky", t


def test_proteomics_board_maps_to_proteomics_pipeline_repo():
    m = json.loads((REPO / "state" / "fleet" / "board_repos.json").read_text())
    assert m.get("proteomics") == "proteomics-pipeline", m.get("proteomics")


def test_balloon_board_dispatches():
    flags = json.loads((REPO / "state" / "fleet" / "board_flags.json").read_text())
    assert not flags.get("balloon", {}).get("no_llm_dispatch"), flags.get("balloon")


def test_spatial_target_env_sets_review_task(tmp_path):
    rl = _load("review_loop", "review_loop.py")
    t = _targets()["proteomics-pipeline"]
    t = dict(t, slug="proteomics-pipeline")
    env = rl.build_env(t, "detect", state_dir=tmp_path, base_env={})
    assert env.get("REVIEW_TASK") == "spatial_review", env.get("REVIEW_TASK")


def test_spatial_task_designates_openai_reviewer():
    ra = _load("reviewer_assign", "reviewer_assign.py")
    profiles = [
        {"profile": "worker-reviewer-glm", "family": "zhipu", "cost_rank": 1,
         "capability": "solid"},
        {"profile": "worker-reviewer-kimi", "family": "moonshot", "cost_rank": 4,
         "capability": "pro"},
        {"profile": "worker-reviewer-openai", "family": "openai", "cost_rank": 0,
         "capability": "pro", "tasks": ["spatial_review", "visual_review"]},
    ]
    live = {"worker-reviewer-glm", "worker-reviewer-kimi", "worker-reviewer-openai"}
    provisioned = {p["profile"] for p in profiles}
    # A spatial review must route to the OpenAI reviewer, evicting the cheap
    # general lanes (spatial is DESIGNATED-first for a matching task).
    chosen = ra.choose(profiles, "deepseek", live, "risky", None,
                       task="spatial_review", provisioned=provisioned)
    assert chosen == "worker-reviewer-openai", chosen


if __name__ == "__main__":
    import tempfile
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(Path(tempfile.mkdtemp())) if name.endswith("env_sets_review_task") else fn()
            print("PASS", name)
    print("astra spatial routing: OK")
