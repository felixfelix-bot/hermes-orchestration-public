#!/usr/bin/env python3
"""kanban_git._divergence_guard must block a stale/diverged clone from syncing.

2026-10-08: after the history squash, an old clone shares no ancestry with
origin; `git pull --rebase` would replay thousands of commits and re-bloat the
shared repo. The guard must refuse (return 3) in that case and when the local
branch is implausibly far ahead.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
KG_PATH = Path(os.environ.get("KG_PATH", HERE.parent / "scripts" / "fleet" / "kanban_git.py"))


def _load():
    spec = importlib.util.spec_from_file_location("kanban_git_under_test", KG_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fake_git(merge_base_rc, merge_base_out, ahead_out):
    def fake(repo, *args, timeout=None):
        if args[:1] == ("merge-base",):
            return subprocess.CompletedProcess([], merge_base_rc, merge_base_out, "")
        if args[:2] == ("rev-list", "--count"):
            return subprocess.CompletedProcess([], 0, ahead_out, "")
        return subprocess.CompletedProcess([], 0, "", "")
    return fake


def test_unrelated_history_is_refused(tmp_path, monkeypatch):
    kg = _load()
    monkeypatch.setattr(kg, "_git", _fake_git(1, "", "0"))
    assert kg._divergence_guard(tmp_path, "master") == 3


def test_empty_merge_base_is_refused(tmp_path, monkeypatch):
    kg = _load()
    monkeypatch.setattr(kg, "_git", _fake_git(0, "  \n", "0"))
    assert kg._divergence_guard(tmp_path, "master") == 3


def test_far_ahead_is_refused(tmp_path, monkeypatch):
    kg = _load()
    monkeypatch.setattr(kg, "_git", _fake_git(0, "abc123", "5000\n"))
    assert kg._divergence_guard(tmp_path, "master") == 3


def test_small_lead_is_allowed(tmp_path, monkeypatch):
    kg = _load()
    monkeypatch.setattr(kg, "_git", _fake_git(0, "abc123", "3\n"))
    assert kg._divergence_guard(tmp_path, "master") == 0
