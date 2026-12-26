#!/usr/bin/env python3
"""Reaper TTL + multi-repo discovery (Phase 3, 2026-10-30)."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REAPER = ROOT / "scripts/fleet/worktree-reaper.sh"


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "master")
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    (path / "a").write_text("a")
    _git(path, "add", "-A")
    _git(path, "commit", "-qm", "init")
    return path


def _worktree(repo: Path, name: str) -> Path:
    wt = repo.parent / name
    _git(repo, "worktree", "add", "-q", "-b", name, str(wt))
    return wt


def test_reaper_respects_max_age(tmp_path):
    repo = _repo(tmp_path / "repo")
    old = _worktree(repo, "old-merged")
    fresh = _worktree(repo, "fresh-merged")
    t = time.time() - 30 * 86400
    os.utime(old, (t, t))

    out = subprocess.run(
        ["bash", str(REAPER), "--dry-run", "--max-age-days", "7",
         "--repo", str(repo)],
        capture_output=True, text=True, check=True).stdout
    assert f"WOULD-PRUNE old-merged" in out
    assert f"WOULD-PRUNE fresh-merged" not in out
    assert old.exists() and fresh.exists()


def test_reaper_discovers_repos_under_home(tmp_path):
    """With no --repo, ~/repos/* git checkouts are included."""
    home = tmp_path / "home"
    primary = _repo(home / "hermes-orchestration")
    other = _repo(home / "repos" / "other-repo")
    wt = _worktree(other, "old-merged")
    t = time.time() - 30 * 86400
    os.utime(wt, (t, t))
    env = dict(os.environ, HOME=str(home))
    out = subprocess.run(
        ["bash", str(REAPER), "--dry-run", "--max-age-days", "7"],
        capture_output=True, text=True, check=True, env=env).stdout
    assert "other-repo" in out and "WOULD-PRUNE old-merged" in out
    assert str(primary) in out


def test_units_and_role_wiring():
    for d in ("systemd", "config/desired/systemd"):
        assert (ROOT / d / "worktree-orphan-audit.service").is_file()
        assert (ROOT / d / "worktree-orphan-audit.timer").is_file()
    role = (ROOT / "roles/23-state-sync/tasks/main.yml").read_text()
    assert "worktree-orphan-audit.timer" in role
