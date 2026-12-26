#!/usr/bin/env python3
"""Tests for the home-repo / embedded-credential guard."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "fleet" / "fleet_home_repo_guard.py"
spec = importlib.util.spec_from_file_location("fleet_home_repo_guard", SCRIPT)
gh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gh)


def test_clean_home_has_no_problems():
    assert gh.evaluate(Path("/home/u"), False, ["https://github.com/o/r.git"]) == []


def test_home_repo_is_flagged():
    probs = gh.evaluate(Path("/home/u"), True, [])
    assert any("git worktree" in p for p in probs)


def test_embedded_token_is_flagged():
    probs = gh.evaluate(
        Path("/home/u"), True,
        ["https://" + "x-access-token" + ":" + "token" + "@example.invalid/repository.git"])
    assert any("embeds a credential" in p for p in probs)
