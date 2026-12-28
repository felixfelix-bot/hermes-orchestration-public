#!/usr/bin/env python3
"""Tests for scripts/fleet/offload_guard.py."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import offload_guard as og  # noqa: E402


def test_project_build_dirs_are_protected():
    for p in ["/home/u/worktrees", "/home/u/repos", "/home/u/.hermes",
              "/home/u/.local", "/home/u/toolchains", "/home/u/.venv",
              "/home/u/market/node_modules", "/home/u/esp-miner",
              "/home/u/.platformio", "/home/u/cargo-build",
              "/home/u/jdk-21", "/home/u/android-sdk",
              "/home/u/.hermes/bot/fleet_lkg"]:
        assert og.is_protected(p), p


def test_cold_archives_and_caches_are_allowed():
    for p in ["/home/u/reports", "/home/u/reviews", "/home/u/Downloads",
              "/home/u/media", "/home/u/reports/reviews", "/home/u/archives"]:
        assert not og.is_protected(p), p


def test_inside_protected_root_is_protected():
    assert og.is_protected("/home/u/repos/market")
    assert og.is_protected("/home/u/worktrees/t_123")


def test_classify_reasons_and_cli_exit(capsys):
    assert "protected directory name: toolchains" in og.classify(
        "/home/u/toolchains")[0]
    rc = og.main(["/home/u/reports", "/home/u/toolchains", "--json"])
    assert rc == 2
    import json
    out = json.loads(capsys.readouterr().out)
    assert out[0]["protected"] is False
    assert out[1]["protected"] is True


def test_clean_paths_exit_zero():
    assert og.main(["/home/u/reports", "/home/u/Downloads"]) == 0
