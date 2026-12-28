#!/usr/bin/env python3
"""consolidate-branch.sh must work from a LINKED WORKTREE.

Found live 2026-10-09 while consolidating the 85-proteomics-runner work: the
script guards with `[ -d "$REPO/.git" ]`, but a linked worktree's `.git` is a
FILE (a gitdir pointer), so every consolidation attempted from a worktree — the
fleet's mandated authoring location — bailed out with "not a git repo".

The test runs `--dry-run`, which exercises the guard and the default-branch
resolution without merging, tagging or pushing anything.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "git" / "consolidate-branch.sh"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_consolidate_branch_accepts_a_linked_worktree(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "operator@example.com")
    _git(repo, "config", "user.name", "test")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-qm", "init")

    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "pr/feature", str(worktree))
    assert (worktree / ".git").is_file(), "a linked worktree's .git is a file by construction"

    proc = subprocess.run(
        ["bash", str(SCRIPT), str(worktree), "pr/feature", "--dry-run"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
    assert "not a git repo" not in (proc.stdout + proc.stderr)
    assert "consolidate] " in proc.stdout, "the script must get as far as reporting its role/default"
