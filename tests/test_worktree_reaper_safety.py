"""Safety contracts for scripts/fleet/worktree-reaper.sh (2026-11-28).

The live script ignored untracked files and applied by default; a merged
worktree with untracked source could be removed with --force. These tests pin
the new contract:

* default is dry-run; pruning requires --apply;
* a worktree with untracked source is skipped;
* untracked build dirs (node_modules/target/.pio/.venv/__pycache__) do not block;
* --archive-untracked preserves the untracked files before removal;
* the default age gate is 30 days.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "fleet" / "worktree-reaper.sh"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True, capture_output=True, text=True, timeout=60,
    )


def _make_repo(tmp_path: Path, age_days: int = 0) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "init")
    _git(repo, "branch", "merged-work")
    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(wt), "merged-work")
    if age_days:
        ts = time.time() - age_days * 86400
        os.utime(wt, (ts, ts))
    return repo, wt


def _age(path: Path, days: int) -> None:
    ts = time.time() - days * 86400
    os.utime(path, (ts, ts))


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), "--repo", str(repo), *args],
        capture_output=True, text=True, timeout=120,
    )


def test_default_is_dry_run(tmp_path):
    repo, wt = _make_repo(tmp_path, age_days=31)
    p = _run(repo)
    assert p.returncode == 0, p.stderr
    assert "WOULD-PRUNE" in p.stdout
    assert wt.exists(), "default must not remove anything"


def test_apply_prunes_clean_merged_worktree(tmp_path):
    repo, wt = _make_repo(tmp_path, age_days=31)
    p = _run(repo, "--apply")
    assert p.returncode == 0, p.stderr
    assert not wt.exists()
    assert "pruned" in p.stdout


def test_untracked_source_blocks_prune(tmp_path):
    repo, wt = _make_repo(tmp_path, age_days=31)
    (wt / "notes.txt").write_text("unique\n")
    _age(wt, 31)
    p = _run(repo, "--apply")
    assert p.returncode == 0, p.stderr
    assert wt.exists(), "untracked source must prevent removal"
    assert (wt / "notes.txt").exists()
    assert "SKIP-UNTRACKED" in p.stdout


def test_untracked_build_dir_does_not_block(tmp_path):
    repo, wt = _make_repo(tmp_path, age_days=31)
    (wt / "node_modules" / "dep").mkdir(parents=True)
    (wt / "node_modules" / "dep" / "index.js").write_text("x\n")
    _age(wt, 31)
    p = _run(repo, "--apply")
    assert p.returncode == 0, p.stderr
    assert not wt.exists(), "build dirs are regenerable and must not block"


def test_default_age_gate_is_30_days(tmp_path):
    repo, wt = _make_repo(tmp_path, age_days=10)
    p = _run(repo, "--apply")
    assert p.returncode == 0, p.stderr
    assert wt.exists(), "10-day-old worktree must survive the 30-day default"
    p = _run(repo, "--apply", "--max-age-days", "7")
    assert p.returncode == 0, p.stderr
    assert not wt.exists()


def test_archive_untracked_preserves_files(tmp_path):
    repo, wt = _make_repo(tmp_path, age_days=31)
    (wt / "notes.txt").write_text("preserve me\n")
    _age(wt, 31)
    archive = tmp_path / "archive"
    p = _run(repo, "--apply", "--archive-untracked", "--archive-dir", str(archive))
    assert p.returncode == 0, p.stderr
    assert not wt.exists()
    tarballs = list(archive.rglob("*.tar.gz"))
    assert tarballs, "untracked archive was not created"
    out = subprocess.run(
        ["tar", "-tzf", str(tarballs[0])], capture_output=True, text=True, check=True
    ).stdout
    assert "notes.txt" in out


def test_dry_run_does_not_prune_worktree_metadata(tmp_path):
    repo, wt = _make_repo(tmp_path, age_days=31)
    # Make the metadata stale: the directory is gone, but git still lists it.
    shutil.rmtree(wt)
    before = _git(repo, "worktree", "list", "--porcelain").stdout
    assert str(wt) in before
    p = _run(repo)
    assert p.returncode == 0, p.stderr
    after = _git(repo, "worktree", "list", "--porcelain").stdout
    assert str(wt) in after, "dry-run must not prune worktree metadata"
    p = _run(repo, "--apply")
    assert p.returncode == 0, p.stderr
    assert str(wt) not in _git(repo, "worktree", "list", "--porcelain").stdout
