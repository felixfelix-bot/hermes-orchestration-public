#!/usr/bin/env python3
"""Tests for reviewer_coverage_check.py (G6 — no family may starve)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "rcc", ROOT / "scripts" / "fleet" / "reviewer_coverage_check.py")
rcc = importlib.util.module_from_spec(spec)
sys.modules["rcc"] = rcc
spec.loader.exec_module(rcc)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


BENCH = {"models": {
    "q1": {"context_window": 300000, "coding_class": "solid", "tool_use": "good"},
    "q2": {"context_window": 300000, "coding_class": "solid", "tool_use": "good"},
    "weak": {"context_window": 8000, "coding_class": "economy", "tool_use": "ok"},
}}
TIERS = {"tiers": {
    "tier/review-qwen": {"min_context": 262144, "min_coding_class": "solid",
                         "min_tool_use": "good", "candidates": ["q1", "q2", "weak"]},
}}


def main():
    rcc._yaml = lambda name: BENCH if "bench" in name else TIERS
    # single-provider family -> starved
    rcc._provider_map = lambda: {"q1": {"ollama_cloud"}, "q2": {"ollama_cloud"}}
    row = next(r for r in rcc.coverage() if r["tier"] == "tier/review-qwen")
    check("single_family_starved", row["ok"] is False)
    check("weak_excluded_by_floor", "weak" not in row["qualified"])
    # two families -> ok
    rcc._provider_map = lambda: {"q1": {"ollama_cloud"}, "q2": {"neuralwatt"}}
    row2 = next(r for r in rcc.coverage() if r["tier"] == "tier/review-qwen")
    check("two_families_ok", row2["ok"] is True)
    check("families_listed", set(row2["providers"]) == {"ollama_cloud", "neuralwatt"})
    # lane-suffix collapse counts ollama_cloud_2 as one family
    check("family_collapse", rcc._provider_family("ollama_cloud_2") == "ollama_cloud")
    check("family_parent", rcc._provider_family("ollama_cloud") == "ollama_cloud")

    # -- orphan detection: a review-referenced model no lane declares ----------
    rcc._review_family_models = lambda: {
        "worker-reviewer-glm": "glm-5.3",
        "worker-reviewer-hy4": "tencent/hy4-preview",
    }
    rcc._yaml = lambda name: {"tiers": {
        "tier/review-glm": {"candidates": ["glm-5.3"]},
        "tier/review-tencent": {"candidates": ["tencent/hy4-preview"]},
    }}
    pmap = {"glm-5.3": {"ours"}, "deepseek/deepseek-flash": {"deepseek"}}
    orphans = rcc.orphan_models(pmap)
    got = {(o["model"], o["source"]) for o in orphans}
    check("orphan_pool", ("tencent/hy4-preview", "pool:worker-reviewer-hy4") in got)
    check("orphan_tier", ("tencent/hy4-preview", "tier/review-tencent") in got)
    check("live_not_orphan", all(o["model"] != "glm-5.3" for o in orphans))
    # empty registry -> cannot evaluate -> never a false positive
    check("no_pmap_no_fp", rcc.orphan_models({}) == [])

    # -- deliverable-at-the-review-ceiling -------------------------------------
    rcc._yaml = lambda name: {"tiers": {
        "tier/review-glm": {"candidates": ["glm-5.3"]},
        "tier/review-kimi": {"candidates": ["kimi-k3"]},
        "tier/review-qwen": {"candidates": ["qwen3.6-35b"]},
    }}
    rcc._review_ceiling = lambda: 0.70
    rcc._deliverable = lambda m, c: {"glm-5.3": False, "kimi-k3": True,
                                     "qwen3.6-35b": None}[m]
    by = {r["tier"]: r["deliverable"] for r in rcc.deliverable_families()}
    check("deliv_blocked", by["tier/review-glm"] is False)
    check("deliv_true", by["tier/review-kimi"] is True)
    check("deliv_unknown", by["tier/review-qwen"] is None)
    # no candidate deliverable -> the family is blocked (the measured incident)
    rcc._deliverable = lambda m, c: False
    by2 = {r["tier"]: r["deliverable"] for r in rcc.deliverable_families()}
    check("deliv_all_blocked", all(v is False for v in by2.values()))
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
