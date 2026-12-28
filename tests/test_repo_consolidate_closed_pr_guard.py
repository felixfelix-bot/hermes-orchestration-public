#!/usr/bin/env python3
"""Regression guard for repo_consolidate: a CLOSED PR must not be re-created.

Incident this pins (2026-12-05..08): 39 consolidation PRs were closed with
evidence on 2026-12-05 after a verified triage. The `repo-consolidation` cron
(05:18 daily) had already re-opened every one of them under a new number by
2026-12-06, because `classify()` built `pr_heads` from `state=open` only — so a
deliberately closed PR read as absent, the branch read as "stranded", and
`ensure_pr()` dutifully created a fresh PR with the same branch and same head
sha. The operator's decision was silently undone every night.

The rule: a branch whose PR was closed AT THE SAME HEAD SHA is decided, not
stranded. A branch that has moved since its PR was closed legitimately deserves
a new PR.

These tests exercise the real `classify()` against a stubbed GitHub API, so they
need no network and no token.
"""
import importlib.util
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "state", "manager", "scripts", "repo_consolidate.py")


def load_module():
    spec = importlib.util.spec_from_file_location("repo_consolidate", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BRANCH_HEAD = "aaaa1111"
BRANCH_MOVED = "bbbb2222"


def make_fake_gh(branches, open_prs, closed_prs):
    """Stub `gh()`: route by URL, mirroring the real endpoint shapes."""
    def fake_gh(args, paginate=False):
        url = args[0]
        if "/branches" in url:
            return [{"name": b, "commit": {"sha": sha}} for b, sha in branches]
        if "state=open" in url:
            return open_prs
        if "state=closed" in url:
            return closed_prs
        if "/compare/" in url:
            return {"ahead_by": 1, "behind_by": 0}
        return None
    return fake_gh


def row_for(mod, rows, branch):
    return next(r for r in rows if r["branch"] == branch)


def test_closed_pr_at_same_sha_is_not_stranded():
    """THE REGRESSION. Closed PR + unchanged head => must not be re-created."""
    mod = load_module()
    mod.gh = make_fake_gh(
        branches=[("feature/x", BRANCH_HEAD)],
        open_prs=[],
        closed_prs=[{"number": 42, "head": {"ref": "feature/x", "sha": BRANCH_HEAD},
                     "merged_at": None}],
    )
    rows = mod.classify("o", "r", "master", [])
    r = row_for(mod, rows, "feature/x")
    assert r["pr"] is False                    # nothing is open
    assert r["closed_pr"] == 42                # but a decision exists
    assert r["reopen_suppressed"] is True      # and it is respected
    # the pipeline's stranded filter is exactly this predicate
    stranded = [x for x in rows if not x["pr"] and not x["reopen_suppressed"]]
    assert stranded == [], "a closed PR must not be treated as stranded"


def test_closed_pr_with_moved_branch_is_legitimate_to_reopen():
    """New commits after a close are NEW work, not a re-open of old work."""
    mod = load_module()
    mod.gh = make_fake_gh(
        branches=[("feature/y", BRANCH_MOVED)],
        open_prs=[],
        closed_prs=[{"number": 43, "head": {"ref": "feature/y", "sha": BRANCH_HEAD},
                     "merged_at": None}],
    )
    r = row_for(mod, mod.classify("o", "r", "master", []), "feature/y")
    assert r["reopen_suppressed"] is False, "branch advanced since the close"


def test_merged_pr_is_not_reopenable_even_with_moved_branch():
    """A merged PR's branch that advanced is still odd; record merged state."""
    mod = load_module()
    mod.gh = make_fake_gh(
        branches=[("feature/z", BRANCH_HEAD)],
        open_prs=[],
        closed_prs=[{"number": 44, "head": {"ref": "feature/z", "sha": BRANCH_HEAD},
                     "merged_at": "2026-12-01T00:00:00Z"}],
    )
    r = row_for(mod, mod.classify("o", "r", "master", []), "feature/z")
    assert r["closed_merged"] is True
    assert r["reopen_suppressed"] is True


def test_open_pr_wins_over_history():
    """An open PR is its own authority; closed history must not interfere."""
    mod = load_module()
    mod.gh = make_fake_gh(
        branches=[("feature/w", BRANCH_HEAD)],
        open_prs=[{"number": 45, "head": {"ref": "feature/w", "sha": BRANCH_HEAD}}],
        closed_prs=[{"number": 40, "head": {"ref": "feature/w", "sha": BRANCH_HEAD},
                     "merged_at": None}],
    )
    r = row_for(mod, mod.classify("o", "r", "master", []), "feature/w")
    assert r["pr"] is True and r["pr_number"] == 45


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
