"""Tests for scripts/governance/remote_divergence_check.py.

The fleet keeps several remotes (router mirrors, a node-b bare repo, GitHub). They
are allowed to be *behind* the canonical hub — that is just a stale mirror. They
are NOT allowed to be *ahead* of it: a mirror carrying commits the hub lacks is
a second line of history, and "which tree is real" becomes unanswerable.

These tests build throwaway repositories with synthetic remote-tracking refs, so
nothing touches the network.
"""
from __future__ import annotations

import subprocess

import pytest

from scripts.governance.remote_divergence_check import (
    Report,
    check_repo,
    evaluate_counts,
    main,
)


def _git(cwd, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args],
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _repo(tmp_path):
    """A repo with one commit and a synthetic canonical/master ref."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "operator@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/github/master", head)
    return repo, head


def _extra_commit(repo, name="b.txt"):
    (repo / name).write_text(name)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"add {name}")
    return _git(repo, "rev-parse", "HEAD")


# ── pure verdict logic ──────────────────────────────────────────────────────

def test_equal_counts_are_not_divergence():
    states = evaluate_counts(
        canonical_ref="github/master",
        counts={"github": (0, 0), "origin": (0, 0)},
    )
    assert all(s.ahead == 0 for s in states)
    assert Report("github/master", states, []).ok is True


def test_mirror_behind_is_allowed():
    states = evaluate_counts(
        canonical_ref="github/master",
        counts={"origin": (0, 2143)},
    )
    origin = next(s for s in states if s.remote == "origin")
    assert origin.ahead == 0 and origin.behind == 2143
    assert Report("github/master", states, []).ok is True


def test_mirror_ahead_is_divergence_and_is_named():
    states = evaluate_counts(
        canonical_ref="github/master",
        counts={"origin": (0, 2143), "upstream": (2, 5)},
    )
    report = Report("github/master", states, [])
    assert report.ok is False
    assert [s.remote for s in report.divergent] == ["upstream"]


# ── repository inspection ───────────────────────────────────────────────────

def test_check_repo_equal_and_behind(tmp_path):
    repo, head = _repo(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/master", head)   # equal
    report = check_repo(repo, canonical="github", branch="master",
                        remotes=["origin"])
    assert report.ok is True
    assert report.states[0].behind == 0


def test_check_repo_detects_mirror_ahead(tmp_path):
    repo, head = _repo(tmp_path)
    extra = _extra_commit(repo)
    _git(repo, "update-ref", "refs/remotes/origin/master", extra)
    report = check_repo(repo, canonical="github", branch="master",
                        remotes=["origin"])
    assert report.ok is False
    assert report.divergent[0].remote == "origin"
    assert report.divergent[0].ahead == 1


def test_check_repo_skips_remotes_without_ref(tmp_path):
    repo, head = _repo(tmp_path)
    _git(repo, "update-ref", "refs/remotes/origin/master", head)
    report = check_repo(repo, canonical="github", branch="master",
                        remotes=["origin", "never-fetched"])
    # origin is fetched and equal; never-fetched has no ref and must not fail the gate
    assert report.skipped == ["never-fetched"]
    assert report.ok is True


def test_missing_canonical_is_not_green(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "config", "user.email", "operator@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "a.txt").write_text("a")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    with pytest.raises(SystemExit) as exc:
        check_repo(repo, canonical="github", branch="master")
    assert exc.value.code == 2


# ── CLI ─────────────────────────────────────────────────────────────────────

def test_main_exit_codes(tmp_path, capsys):
    repo, _head = _repo(tmp_path)
    assert main(["--repo", str(repo), "--canonical", "github",
                 "--branch", "master", "--remotes", "origin"]) == 0

    extra = _extra_commit(repo)
    _git(repo, "update-ref", "refs/remotes/origin/master", extra)
    assert main(["--repo", str(repo), "--canonical", "github",
                 "--branch", "master", "--remotes", "origin"]) == 1
    out = capsys.readouterr().out
    assert "DIVERGENT" in out and "origin" in out
