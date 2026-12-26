#!/usr/bin/env python3
"""Tests for should_open_pr() — the single gate on PR creation.

Three independent conditions, all required. Each test isolates one, because a
regression in any of them re-creates duplicates:
  * the repo opted in,
  * no PR is already open,
  * no PR was closed at this same head sha.
"""
import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))
RUNNER = os.path.expanduser("~/.hermes/scripts/repo_consolidate.py")


def load():
    spec = importlib.util.spec_from_file_location("runner_gate", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def row(pr=False, pr_number=None, reopen_suppressed=False):
    return {"branch": "b", "pr": pr, "pr_number": pr_number,
            "reopen_suppressed": reopen_suppressed}


def test_repo_not_opted_in_never_opens():
    """The default (`open_prs` absent) must not create PRs."""
    m = load()
    assert m.should_open_pr(row(), allow_open=False) is False
    assert m.should_open_pr(row(reopen_suppressed=False), allow_open=False) is False


def test_opted_in_but_already_open_does_not_duplicate():
    m = load()
    assert m.should_open_pr(row(pr=True, pr_number=739), allow_open=True) is False


def test_opted_in_and_closed_at_same_sha_is_suppressed():
    """THE REGRESSION: this is the 39 re-created PRs."""
    m = load()
    assert m.should_open_pr(row(reopen_suppressed=True), allow_open=True) is False


def test_opted_in_genuinely_undecided_opens():
    m = load()
    assert m.should_open_pr(row(), allow_open=True) is True


def test_branch_advanced_since_close_is_new_work():
    """Classify sets reopen_suppressed=False when the branch moved, so this opens."""
    m = load()
    assert m.should_open_pr(row(reopen_suppressed=False), allow_open=True) is True


def test_classify_marks_the_suppression_correctly():
    """End-to-end through classify(): closed at same sha => suppressed."""
    m = load()
    sha = "aaaa1111"

    def fake_gh(args, paginate=False):
        u = args[0]
        if "/branches" in u:
            return [{"name": "feature/x", "commit": {"sha": sha}}]
        if "state=open" in u:
            return []
        if "state=closed" in u:
            return [{"number": 42, "head": {"ref": "feature/x", "sha": sha},
                     "merged_at": None}]
        if "/compare/" in u:
            return {"ahead_by": 1, "behind_by": 0}
        return None

    m.gh = fake_gh
    rows = m.classify("o", "r", "master", [])
    r = rows[0]
    assert r["closed_pr"] == 42
    assert r["reopen_suppressed"] is True
    assert m.should_open_pr(r, allow_open=True) is False
