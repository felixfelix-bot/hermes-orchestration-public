#!/usr/bin/env python3
"""Unit tests for pr_rereview_request (§15.5). Run:
  python3 -m pytest scripts/fleet/test_pr_rereview_request.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load():
    spec = importlib.util.spec_from_file_location("rrr", HERE / "pr_rereview_request.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


rr = _load()


def _rev(login, commit, state):
    return {"user": {"login": login}, "commit_id": commit, "state": state}


def test_target_when_review_predates_tip():
    reviews = [_rev("Franchovy", "old1", "APPROVED")]
    assert rr.rereview_targets("new1", reviews, set()) == ["Franchovy"]


def test_no_target_when_review_at_tip():
    reviews = [_rev("Franchovy", "new1", "APPROVED")]
    assert rr.rereview_targets("new1", reviews, set()) == []


def test_no_target_when_already_requested():
    reviews = [_rev("Franchovy", "old1", "CHANGES_REQUESTED")]
    assert rr.rereview_targets("new1", reviews, {"Franchovy"}) == []


def test_ignores_our_own_and_comment_reviews():
    reviews = [_rev("example-user", "old1", "APPROVED"),
               _rev("hkarani", "old1", "COMMENTED")]
    assert rr.rereview_targets("new1", reviews, set()) == []


def test_newest_review_per_reviewer_wins():
    reviews = [_rev("Franchovy", "old1", "CHANGES_REQUESTED"),
               _rev("Franchovy", "new1", "APPROVED")]
    assert rr.rereview_targets("new1", reviews, set()) == []


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
