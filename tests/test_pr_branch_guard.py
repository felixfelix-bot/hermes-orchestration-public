#!/usr/bin/env python3
"""Tests for the PR-branch guard (D-135 §23).

Run: /usr/bin/python3 -m pytest tests/test_pr_branch_guard.py -q
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "git"
GUARD = HERE / "pr-branch-guard.sh"


def _repo(d: Path) -> Path:
    r = d / "fork"
    r.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], env=env, check=True)
    (r / "f").write_text("x")
    subprocess.run(["git", "-C", str(r), "add", "-A"], env=env, check=True)
    subprocess.run(["git", "-C", str(r), "commit", "-q", "--no-verify", "-m", "i"],
                   env=env, check=True)
    subprocess.run(["git", "-C", str(r), "remote", "add", "origin",
                    "https://github.com/upstream/repo.git"], check=True)
    return r


def _check(repo, rname, rurl, branch, extra_env=None):
    env = dict(os.environ, **(extra_env or {}))
    return subprocess.run(
        ["bash", str(GUARD), "check", str(repo), rname, rurl, branch],
        capture_output=True, text=True, env=env)


def test_owner_remote_allows_plain_branch(tmp_path):
    r = _repo(tmp_path)
    # origin is the owner (same owner) -> not a PR push -> allow
    assert _check(r, "origin", "https://github.com/upstream/repo.git",
                  "feature/x").returncode == 0


def test_ngit_requires_pr_prefix(tmp_path):
    r = _repo(tmp_path)
    res = _check(r, "ngit", "nostr://npub1x/relay/repo", "feature/x")
    assert res.returncode == 1 and "pr/" in (res.stdout + res.stderr)


def test_fork_requires_pr_prefix(tmp_path):
    r = _repo(tmp_path)
    assert _check(r, "felixfelix",
                  "https://github.com/example-user/repo.git",
                  "feature/x").returncode == 1
    assert _check(r, "felixfelix",
                  "https://github.com/example-user/repo.git",
                  "pr/feature-x").returncode == 0


def test_exempt_branches(tmp_path):
    r = _repo(tmp_path)
    for b in ("master", "main", "ci/smoke", "dependabot/cargo/x",
              "archive/old", "release/v1", "hotfix/x"):
        assert _check(r, "ngit", "nostr://npub1x/r/repo", b).returncode == 0, b


def test_nonpr_ok_escape_hatch(tmp_path):
    r = _repo(tmp_path)
    assert _check(r, "ngit", "nostr://npub1x/r/repo", "feature/x",
                  {"NONPR_OK": "1"}).returncode == 0


def test_prepush_reads_stdin(tmp_path):
    r = _repo(tmp_path)
    refs = "refs/heads/feature/x abc123 refs/heads/feature/x def456\n"
    res = subprocess.run(
        ["bash", str(GUARD), "pre-push", str(r), "ngit", "nostr://npub1x/r/repo"],
        input=refs, capture_output=True, text=True)
    assert res.returncode == 1
    refs_ok = "refs/heads/pr/x abc123 refs/heads/pr/x def456\n"
    assert subprocess.run(
        ["bash", str(GUARD), "pre-push", str(r), "ngit", "nostr://npub1x/r/repo"],
        input=refs_ok, capture_output=True, text=True).returncode == 0
