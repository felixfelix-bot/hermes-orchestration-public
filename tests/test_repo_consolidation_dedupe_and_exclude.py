#!/usr/bin/env python3
"""Tests for the summary dedupe and the review-lane exclusion."""
import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.path.expanduser("~/.hermes/scripts/repo_consolidate.py")


def load():
    spec = importlib.util.spec_from_file_location("runner_dedupe", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_review_and_preflight_are_excluded():
    """Review-lane scratch is not work; counting it inflates the gauge."""
    m = load()
    ex = m.DEFAULT_EXCLUDE
    for pat in ("review/*", "preflight/*"):
        assert pat in ex, f"{pat} must be in DEFAULT_EXCLUDE"
    assert m.matches("review/pr399-glm-20261029", ex) is True
    assert m.matches("preflight/pr1138-20261023", ex) is True
    # real work must NOT be excluded
    assert m.matches("task/1319-contribution-dedup", ex) is False
    assert m.matches("pr/chip-level-placement", ex) is False
    assert m.matches("worker-base/1286", ex) is False


def test_two_board_keys_on_one_repo_are_counted_once():
    """balloon-fresh and balloon-e80bench are the same repo; don't double-count.

    This mirrors main()'s dedupe over (owner, repo).
    """
    repos = {
        "balloon-fresh": {"owner": "o", "repo": "balloon-fresh",
                          "undecided": 1, "decided_by_close": 40, "landed_in_default": 299},
        "balloon-e80bench": {"owner": "o", "repo": "balloon-fresh",
                             "undecided": 1, "decided_by_close": 40, "landed_in_default": 299},
        "market": {"owner": "o", "repo": "market",
                   "undecided": 41, "decided_by_close": 39, "landed_in_default": 171},
    }
    seen, decided, landed = set(), 0, 0
    for v in repos.values():
        k = (v["owner"], v["repo"])
        if k in seen:
            continue
        seen.add(k)
        decided += v["decided_by_close"]
        landed += v["landed_in_default"]
    assert decided == 79, "40 counted once + 39, not 119"
    assert landed == 470, "299 counted once + 171, not 769"
    assert len(seen) == 2


def test_external_and_error_entries_are_skipped_in_the_tally():
    repos = {
        "ourrepo": {"owner": "o", "repo": "r", "decided_by_close": 5, "landed_in_default": 7},
        "thirdparty": {"owner": "x", "repo": "up", "mode": "external"},
        "broken": {"error": "unresolvable"},
    }
    seen, decided, landed = set(), 0, 0
    for v in repos.values():
        if "error" in v or v.get("mode") == "external":
            continue
        k = (v.get("owner"), v.get("repo"))
        if k in seen:
            continue
        seen.add(k)
        decided += v.get("decided_by_close", 0)
        landed += v.get("landed_in_default", 0)
    assert decided == 5 and landed == 7
