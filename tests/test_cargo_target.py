"""Tests for the per-worktree cargo target helpers (2026-11-28)."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts" / "fleet" / "cargo-target.sh"
PRUNE = ROOT / "scripts" / "fleet" / "cargo-target-prune.sh"


def test_wrapper_sets_per_worktree_dir(tmp_path):
    wt = tmp_path / "my-worktree"
    wt.mkdir()
    root = tmp_path / "targets"
    env = os.environ.copy()
    env.pop("CARGO_TARGET_DIR", None)
    env["CARGO_TARGET_ROOT"] = str(root)
    p = subprocess.run(
        ["bash", str(WRAPPER), "env"], cwd=wt, env=env,
        capture_output=True, text=True, check=True,
    )
    expected = root / "my-worktree"
    assert f"CARGO_TARGET_DIR={expected}" in p.stdout
    assert expected.is_dir()


def test_wrapper_respects_existing_target_dir(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    env = os.environ.copy()
    env["CARGO_TARGET_DIR"] = str(tmp_path / "already")
    p = subprocess.run(
        ["bash", str(WRAPPER), "env"], cwd=wt, env=env,
        capture_output=True, text=True, check=True,
    )
    assert str(tmp_path / "already") in p.stdout


def test_prune_removes_only_stale_dirs(tmp_path):
    root = tmp_path / "targets"
    old = root / "old"
    new = root / "new"
    old.mkdir(parents=True)
    new.mkdir()
    ts = time.time() - 20 * 86400
    os.utime(old, (ts, ts))
    p = subprocess.run(
        ["bash", str(PRUNE), "14"], env={**os.environ, "CARGO_TARGET_ROOT": str(root)},
        capture_output=True, text=True, check=True,
    )
    assert not old.exists()
    assert new.exists()
    assert "old" in p.stdout


def test_prune_missing_root_is_noop(tmp_path):
    p = subprocess.run(
        ["bash", str(PRUNE), "14"],
        env={**os.environ, "CARGO_TARGET_ROOT": str(tmp_path / "absent")},
        capture_output=True, text=True, check=True,
    )
    assert p.returncode == 0
