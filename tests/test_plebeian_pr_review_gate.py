#!/usr/bin/env python3
"""Unit tests for the plebeian PR review gate tip-coverage fix (§15.4). Run:
  python3 -m pytest tests/test_plebeian_pr_review_gate.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
GATE = HERE.parent / "state" / "manager" / "scripts" / "plebeian-pr-review-gate.py"


def _load():
    spec = importlib.util.spec_from_file_location("prg", GATE)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


g = _load()
NOW = 1_000_000.0


def test_needs_review_covered_at_tip():
    assert g.needs_review({}, "abc", True, False, NOW, 21600) is False


def test_needs_review_api_failure_falls_back_to_markers():
    assert g.needs_review({}, "abc", None, False, NOW, 21600) is True
    st = {"last_dispatched_commit": "abc"}
    assert g.needs_review(st, "abc", None, False, NOW, 21600) is False


def test_needs_review_redispatch_cooldown():
    st = {"last_dispatched_commit": "abc", "last_dispatched_at": NOW - 10}
    assert g.needs_review(st, "abc", False, False, NOW, 21600) is False
    # explicitly re-requested -> dispatch despite cooldown
    assert g.needs_review(st, "abc", False, True, NOW, 21600) is True
    # head moved -> dispatch
    assert g.needs_review(st, "new", False, False, NOW, 21600) is True
    # cooldown elapsed -> dispatch
    st2 = {"last_dispatched_commit": "abc", "last_dispatched_at": NOW - 99999}
    assert g.needs_review(st2, "abc", False, False, NOW, 21600) is True


def test_reviews_by_us_at():
    g.gh_api = lambda endpoint: [
        {"user": {"login": "example-user"}, "commit_id": "abc"},
        {"user": {"login": "someone-else"}, "commit_id": "zzz"},
    ]
    assert g.reviews_by_us_at(1, "abc") is True
    assert g.reviews_by_us_at(1, "def") is False
    g.gh_api = lambda endpoint: None
    assert g.reviews_by_us_at(1, "abc") is None


def test_requested_us():
    g.gh_api = lambda endpoint: {"users": [{"login": "fleet"}]}
    assert g.requested_us(1) is True
    g.gh_api = lambda endpoint: {"users": [{"login": "hkarani"}]}
    assert g.requested_us(1) is False


class _MP:
    def __init__(self):
        self._orig = {}

    def patch(self, obj, val):
        self._orig[obj] = obj
        self._saved = val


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
