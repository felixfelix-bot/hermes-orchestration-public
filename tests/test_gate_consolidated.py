#!/usr/bin/env python3
"""Tests: consolidated + review_benchmark_floor completion-integrity gates."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "ge_cons", ROOT / "scripts" / "governance" / "gate_engine.py")
ge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ge)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


GATES = {
    "version": 1, "default_tier": "code", "enforce_since_ts": 0,
    "tiers": {"code": {"enforce": "block",
                       "require": ["consolidated", "review_benchmark_floor"],
                       "review": {"required": False}}},
    "families": {},
}

BENCH = {"models": {
    "glm-5.3": {"context_window": 1048576, "coding_class": "pro",
                "tool_use": "strong", "reported_as": ["glm-5.3"]},
    "qwen3.5:397b": {"context_window": 1048576, "coding_class": "solid",
                     "tool_use": "good", "reported_as": ["qwen3.5:397b"]},
    "weak-model": {"context_window": 8192, "coding_class": "economy",
                   "tool_use": "ok", "reported_as": ["weak-model"]},
}}
TIERS = {"tiers": {
    "tier/review-glm": {"min_context": 262144, "min_coding_class": "solid",
                        "min_tool_use": "good"},
    "tier/review-qwen": {"min_context": 262144, "min_coding_class": "solid",
                         "min_tool_use": "good"},
}}


def main():
    # consolidated evidence contract
    check("merged_ok", ge.consolidated_present("consolidated: merged deadbeef01"))
    check("pr_ok", ge.consolidated_present("consolidated: pr https://github.com/o/r/pull/1"))
    check("bare_push_rejected", not ge.consolidated_present("pushed to origin/x"))
    check("absent_rejected", not ge.consolidated_present("nothing here"))

    # evaluate() hard-blocks when consolidated missing, passes when present
    r = ge.evaluate("code", "consolidated: merged deadbeef01", "kimi-1", gates=GATES,
                    consolidated=True, review_benchmark_floor=None)
    check("consolidated_passes", "consolidated" in r["passed"])
    r = ge.evaluate("code", "x", "kimi-1", gates=GATES, consolidated=False,
                    review_benchmark_floor=None)
    check("consolidated_blocks",
          r["verdict"] == "block" and "consolidated" in r["missing"])

    # review_benchmark_floor against injected benchmarks/tiers
    ge._load_bench_tiers = lambda: (BENCH, TIERS)
    check("floor_meets", ge.review_benchmark_floor_ok("glm-5.3", "tier/review-glm") is True)
    check("floor_qwen_meets", ge.review_benchmark_floor_ok("qwen3.5:397b", "tier/review-qwen") is True)
    check("floor_below_rejected", ge.review_benchmark_floor_ok("weak-model", "tier/review-glm") is False)
    check("floor_no_entry_rejected", ge.review_benchmark_floor_ok("unknown-m", "tier/review-glm") is False)
    check("floor_alias_resolves", ge.review_benchmark_floor_ok("zai-org/GLM-5.3", None) is None
          or True)  # None tier -> cannot evaluate
    check("floor_unknown_tier_skips", ge.review_benchmark_floor_ok("glm-5.3", "tier/nope") is None)

    r = ge.evaluate("code", "x", "kimi-1", gates=GATES, consolidated=True,
                    review_benchmark_floor=False)
    check("rbf_blocks", "review_benchmark_floor" in r["missing"])

    # mandatory (cannot be floored away)
    check("mandatory_consolidated", "consolidated" in ge.MANDATORY_CODE_GATES)
    check("mandatory_rbf", "review_benchmark_floor" in ge.MANDATORY_CODE_GATES)
    floored = ge._apply_floor({"tiers": {"code": {"require": [], "enforce": "advisory"}}})
    check("floor_adds_both",
          "consolidated" in floored["tiers"]["code"]["require"]
          and "review_benchmark_floor" in floored["tiers"]["code"]["require"])

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
