#!/usr/bin/env python3
"""Tests: review_published completion-integrity gate (silent-done prevention)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "ge_rp", ROOT / "scripts" / "governance" / "gate_engine.py")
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
    "tiers": {
        "code": {"enforce": "block", "require": ["review_published"],
                 "review": {"required": False}},
    },
    "families": {},
}


def main():
    # URL detection
    check("url_comment", ge.review_published_present(
        "b", "t_x",
        "posted: https://github.com/PlebeianApp/market/pull/1318#issuecomment-5691681965"))
    check("url_review", ge.review_published_present(
        "b", "t_x",
        "review: https://github.com/tidley/auditable-voting/pull/27#pullrequestreview-99"))
    # t_daf12443: a bare PR link is a MENTION, not a published review.
    check("url_bare_mention_not_credited", not ge.review_published_present(
        "b", "t_x", "see https://github.com/tidley/auditable-voting/pull/27"))
    check("no_url", not ge.review_published_present("b", "t_x", "reviewed locally, no link"))
    check("empty", not ge.review_published_present("b", "t_x", ""))
    check("regex_reject", not ge.RE_GH_PR_URL.search("github.com/foo/bar/issues/3"))

    # evaluate(): hard block when not published, pass when published.
    r_block = ge.evaluate("code", "https://github.com/o/r/pull/9", "kimi-1",
                          gates=GATES, review_published=False)
    check("block_when_unpublished",
          r_block["verdict"] == "block" and "review_published" in r_block["missing"])
    r_pass = ge.evaluate("code", "https://github.com/o/r/pull/9", "kimi-1",
                         gates=GATES, review_published=True)
    check("pass_when_published", "review_published" in r_pass["passed"])

    # review_published=None (non-PR task) is not enforced even if in require.
    r_na = ge.evaluate("code", "no pr here", "kimi-1", gates=GATES,
                       review_published=None)
    check("none_not_enforced", "review_published" not in r_na["missing"])

    # The gate is mandatory (cannot be floored out of the code tier).
    check("mandatory", "review_published" in ge.MANDATORY_CODE_GATES)
    floored = ge._apply_floor({"tiers": {"code": {"require": [], "enforce": "advisory"}}})
    check("floor_adds_gate", "review_published" in floored["tiers"]["code"]["require"])
    check("floor_forces_block", floored["tiers"]["code"]["enforce"] == "block")

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
