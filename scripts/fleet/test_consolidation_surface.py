#!/usr/bin/env python3
"""Hermetic tests for consolidation_surface.py.

Run: python3 scripts/fleet/test_consolidation_surface.py
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cs = _load("consolidation_surface")


def test_is_maintainer():
    assert cs.is_maintainer({"permissions": {"maintain": True}})
    assert cs.is_maintainer({"permissions": {"admin": True}})
    assert not cs.is_maintainer({"permissions": {"push": True}})
    assert not cs.is_maintainer({})
    assert not cs.is_maintainer(None)


def test_surface_config_defaults():
    cfg = cs.surface_config({})
    # "auto" = draft only in repos we do NOT control (operator policy
    # 2026-12-05). It was True, which drafted in our own repos too and left
    # finished work sitting unmerged.
    assert cfg["draft"] == "auto"
    assert cfg["open_draft_prs"] is True
    assert cfg["require_maintainer"] is True
    assert cfg["fork_if_not_maintainer"] is True
    assert cfg["max_prs_per_run"] == 50
    assert cfg["analyze_diverged"] is True
    assert cfg["labels"] == ["consolidation", "needs-review"]


def test_select_candidates_clean_and_diverged():
    report = {
        "repos": {
            "r": {
                "owner": "o", "repo": "r", "default": "main", "boards": ["r"],
                "branches": [
                    {"branch": "clean", "ahead": 2, "behind": 0,
                     "kind": "ahead_clean", "pr": False},
                    {"branch": "div", "ahead": 2, "behind": 2,
                     "kind": "diverged", "pr": False},
                    {"branch": "has-pr", "ahead": 2, "behind": 0,
                     "kind": "ahead_clean", "pr": True},
                    {"branch": "merged", "ahead": 0, "behind": 0,
                     "kind": "in_default", "pr": False},
                ],
            }
        }
    }
    clean = cs.select_candidates(report, {"r"}, "ahead_clean")
    assert [c["branch"] for c in clean] == ["clean"]
    assert clean[0]["archive"] == "archive/clean"
    div = cs.select_candidates(report, {"r"}, "diverged")
    assert [c["branch"] for c in div] == ["div"]
    assert cs.select_candidates(report, {"other"}, "diverged") == []


def test_classify_diverged():
    assert cs.classify_diverged([], [], 5, 20) == "superseded"
    assert cs.classify_diverged(["a"], [], 5, 20) == "merge-clean"
    assert cs.classify_diverged(["a"], ["f"], 5, 20) == "port-subset"
    assert cs.classify_diverged(["a"], ["f"] * 21, 5, 20) == "needs-human"
    assert cs.classify_diverged(["a"], ["f"], 101, 20) == "needs-human"


def test_build_pr_body_mentions_archive_and_draft():
    orig = cs.commit_subjects
    cs.commit_subjects = lambda *a, **k: ["`abc123` feat: example"]
    try:
        body = cs.build_pr_body("o", "r", "main", "feature/x", 2, 0)
    finally:
        cs.commit_subjects = orig
    assert "archive/feature-x" in body
    assert "abc123" in body
    assert "draft" in body.lower()
    assert "no auto-merge" in body.lower()


def test_create_draft_pr_is_idempotent():
    orig_existing = cs.existing_open_pr
    orig_run = cs._run
    cs.existing_open_pr = lambda *a, **k: {"html_url": "https://example/pr/1"}
    cs._run = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not create when an open PR exists"))
    try:
        res = cs.create_draft_pr("o", "r", "main", "b", "t", "body", [])
    finally:
        cs.existing_open_pr = orig_existing
        cs._run = orig_run
    assert res == {"status": "exists", "url": "https://example/pr/1"}


def test_archive_tag_dashes_slashes():
    assert cs.archive_tag("feat/x") == "archive/feat-x"
    assert cs.archive_tag("main") == "archive/main"


def test_ensure_fork_returns_none_when_unavailable():
    orig_info = cs.repo_info
    orig_run = cs._run

    class _R:
        returncode = 1

    cs.repo_info = lambda *a, **k: None
    cs._run = lambda *a, **k: _R()
    try:
        assert cs.ensure_fork("o", "r") is None
    finally:
        cs.repo_info = orig_info
        cs._run = orig_run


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
