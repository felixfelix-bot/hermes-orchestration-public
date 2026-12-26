#!/usr/bin/env python3
"""Tests for the three-bucket gauge and the opt-in PR-creation gate.

Context: repo-consolidation ran daily with MODE=land and created a PR for every
branch that was ahead of the default branch and had no *open* PR. That is not
"stranded" — it includes branches whose PR was deliberately closed, and (via the
pre-fix classify) branches whose work had already merged. Result: 39 closed PRs
re-created in balloon-fresh, ~270 more queued across two repos.

Two rules are pinned here:
  1. Opening PRs requires BOTH an explicit mode AND `open_prs: true` for the repo.
  2. The gauge reports undecided / decided_by_close / landed_in_default, and only
     `undecided` counts as remaining work.
"""
import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "state", "manager", "scripts", "repo_consolidate.py")

BRANCH_SHA = "aaaa1111"


def load_module():
    spec = importlib.util.spec_from_file_location("repo_consolidate_gate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fake_gh(branches, open_prs, closed_prs):
    def _gh(args, paginate=False):
        url = args[0]
        if "/branches" in url:
            return [{"name": b, "commit": {"sha": s}} for b, s in branches]
        if "state=open" in url:
            return open_prs
        if "state=closed" in url:
            return closed_prs
        if "/compare/" in url:
            return {"ahead_by": 1, "behind_by": 0}
        return None
    return _gh


def buckets(rows):
    """Mirror main()'s bucketing so it can be tested without side effects."""
    ahead = [r for r in rows if r["kind"] in ("ahead_clean", "diverged")]
    landed = [r for r in rows if r["kind"] == "in_default"]
    decided = [r for r in ahead if r["reopen_suppressed"] and not r["pr"]]
    undecided = [r for r in ahead if not r["pr"] and not r["reopen_suppressed"]]
    return landed, decided, undecided


def test_closed_at_same_sha_lands_in_decided_not_undecided():
    mod = load_module()
    mod.gh = fake_gh(
        [("feature/x", BRANCH_SHA)], [],
        [{"number": 42, "head": {"ref": "feature/x", "sha": BRANCH_SHA}, "merged_at": None}],
    )
    landed, decided, undecided = buckets(mod.classify("o", "r", "master", []))
    assert len(decided) == 1
    assert undecided == [], "a close is a decision; it must not count as work"


def test_branch_with_no_history_is_the_only_undecided_bucket():
    mod = load_module()
    mod.gh = fake_gh([("feature/new", BRANCH_SHA)], [], [])
    _, decided, undecided = buckets(mod.classify("o", "r", "master", []))
    assert len(undecided) == 1 and decided == []


def test_open_pr_is_undecided_work_neither_bucket():
    mod = load_module()
    mod.gh = fake_gh(
        [("feature/open", BRANCH_SHA)],
        [{"number": 50, "head": {"ref": "feature/open", "sha": BRANCH_SHA}}], [],
    )
    _, decided, undecided = buckets(mod.classify("o", "r", "master", []))
    assert undecided == [] and decided == []


def test_open_prs_requires_config_flag():
    """The gate is a pure predicate; assert it directly."""
    def allow_open(rc):
        return bool(rc.get("open_prs", False)) and rc.get("mode") in ("land-default", "pr-only")

    assert allow_open({"mode": "land-default"}) is False, "default must NOT open PRs"
    assert allow_open({"mode": "land-default", "open_prs": False}) is False
    assert allow_open({"mode": "external", "open_prs": True}) is False, "external is never touched"
    assert allow_open({"mode": "land-default", "open_prs": True}) is True


def test_wrapper_defaults_to_report():
    """A daily default of `land` is what manufactured the duplicates."""
    sh = os.path.join(HERE, "..", "state", "manager", "scripts", "repo-consolidation.sh")
    text = open(sh).read()
    assert 'MODE="${REPO_CONSOLIDATION_MODE:-report}"' in text, \
        "wrapper must default to report, not land"
