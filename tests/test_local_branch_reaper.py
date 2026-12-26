#!/usr/bin/env python3
"""Tests for local_branch_reaper.py (Phase 4, 2026-10-30)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import local_branch_reaper as lb  # noqa: E402


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "master")
    _git(r, "config", "user.email", "t@t")
    _git(r, "config", "user.name", "t")
    (r / "a").write_text("a")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "init")
    _git(r, "branch", "merged")
    _git(r, "branch", "state/node-f")
    _git(r, "checkout", "-q", "-b", "unique")
    (r / "b").write_text("b")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "unique work")
    _git(r, "checkout", "-q", "master")
    _git(r, "worktree", "add", "-q", "-b", "wt-branch", str(tmp_path / "wt"))
    return r


def _rows(repo):
    return {r["branch"]: r for r in lb.classify(repo)}


def test_classify_actions(tmp_path):
    rows = _rows(_repo(tmp_path))
    assert rows["master"]["action"] == "skip"
    assert rows["state/node-f"]["action"] == "skip"
    assert rows["wt-branch"]["action"] == "skip" and rows["wt-branch"]["reason"] == "checked-out"
    assert rows["merged"]["action"] == "archive"
    assert rows["unique"]["action"] == "unique" and rows["unique"]["unique"] == 1


def test_dry_run_deletes_nothing(tmp_path, capsys):
    repo = _repo(tmp_path)
    assert lb.main(["--repo", str(repo), "--json"]) == 0
    capsys.readouterr()
    assert lb._run(repo, "rev-parse", "--verify", "-q", "merged").returncode == 0
    assert lb._run(repo, "tag", "-l", "archive/merged-*").stdout.strip() == ""


def test_apply_archives_then_deletes(tmp_path, capsys):
    repo = _repo(tmp_path)
    assert lb.main(["--repo", str(repo), "--apply", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["archive"] == 1
    archived = {r["branch"]: r for r in report["archived"]}
    assert "merged" in archived
    assert lb._run(repo, "rev-parse", "--verify", "-q", "merged").returncode != 0
    assert "unique" in lb._run(repo, "branch", "--list", "unique").stdout
    assert "state/node-f" in lb._run(repo, "branch", "--list", "state/node-f").stdout
    assert lb._run(repo, "tag", "-l", "archive/merged-*").stdout.strip()


def test_units_and_role_wiring():
    for d in ("systemd", "config/desired/systemd"):
        assert (ROOT / d / "local-branch-reaper.service").is_file()
        assert (ROOT / d / "local-branch-reaper.timer").is_file()
    role = (ROOT / "roles/23-state-sync/tasks/main.yml").read_text()
    assert "local-branch-reaper.timer" in role


def test_closed_pr_branch_is_archived_when_opted_in(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "closed-pr", "master")
    (repo / "c").write_text("c")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "closed pr work")
    _git(repo, "checkout", "-q", "master")
    rows = {r["branch"]: r for r in lb.classify(
        repo, include_closed_prs=True,
        pr_state_fn=lambda b: "CLOSED" if b == "closed-pr" else None)}
    assert rows["closed-pr"]["action"] == "archive"
    assert rows["closed-pr"]["reason"] == "pr-closed"
    # without the opt-in it stays unique
    rows2 = {r["branch"]: r for r in lb.classify(repo)}
    assert rows2["closed-pr"]["action"] == "unique"
