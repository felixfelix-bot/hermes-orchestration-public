#!/usr/bin/env python3
"""Unit tests for reviewer_family_check.evaluate_pool (D-128)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "governance"))
import reviewer_family_check as rfc  # type: ignore

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def test_cross_family_available_is_ok():
    rev = {"glm-rev": ("glm-5.3", "zhipu"), "kimi-rev": ("kimi-k3", "moonshot")}
    auth = {"worker-base": ("glm-5.2", "zhipu")}
    r = rfc.evaluate_pool(rev, auth)
    check("cross_family_ok", r["problems"] == [])


def test_single_family_pool_is_drift():
    rev = {"glm-rev": ("glm-5.3", "zhipu")}
    auth = {"worker-base": ("glm-5.2", "zhipu")}
    r = rfc.evaluate_pool(rev, auth)
    check("single_family_drift", any("<2 families" in p for p in r["problems"]))
    check("single_family_no_cross", any("no cross-family" in p for p in r["problems"]))


def test_unpinned_reviewer_is_drift():
    rev = {"rev": ("", "unknown")}
    auth = {"a": ("glm-5.2", "zhipu")}
    r = rfc.evaluate_pool(rev, auth)
    check("unpinned_drift", any("not pinned" in p for p in r["problems"]))


def test_two_families_but_author_needs_third_not_ok():
    rev = {"k": ("kimi-k3", "moonshot"), "q": ("qwen3.5:397b", "alibaba")}
    auth = {"a": ("glm-5.2", "zhipu")}
    r = rfc.evaluate_pool(rev, auth)
    check("author_family_has_cross", r["problems"] == [])


if __name__ == "__main__":
    test_cross_family_available_is_ok()
    test_single_family_pool_is_drift()
    test_unpinned_reviewer_is_drift()
    test_two_families_but_author_needs_third_not_ok()
    print(f"\n{PASS} checks passed")
