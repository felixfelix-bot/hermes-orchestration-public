"""Tests for worktree-gc.py (safe accumulated-worktree collector)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

GC = (Path(__file__).resolve().parent.parent
      / "scripts" / "operator" / "worktree-gc.py")
_spec = importlib.util.spec_from_file_location("worktree_gc_test", GC)
wgc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wgc)


def test_build_only_untracked_is_ok():
    lines = ["?? node_modules/", "?? target/debug/foo", "?? .venv/",
             "?? sub/dir/node_modules/"]
    assert wgc.untracked_only_build_lines(lines) is True


def test_real_source_untracked_is_protected():
    lines = ["?? src/new_feature.py", "?? notes.md"]
    assert wgc.untracked_only_build_lines(lines) is False


def test_single_real_untracked_among_build_blocks_removal():
    lines = ["?? node_modules/", "?? IMPORTANT-PATCH.diff"]
    assert wgc.untracked_only_build_lines(lines) is False


def test_modified_tracked_lines_are_ignored_by_helper():
    # ' M' / ' A' / '??' — only untracked ('??') entries are judged here.
    lines = [" M tracked/file", "?? node_modules/"]
    assert wgc.untracked_only_build_lines(lines) is True


def test_empty_is_ok():
    assert wgc.untracked_only_build_lines([]) is True
