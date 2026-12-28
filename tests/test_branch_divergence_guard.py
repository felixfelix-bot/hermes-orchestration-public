#!/usr/bin/env python3
"""Tests for branch_divergence_guard.py (orphaned WIP + drifted default, L2)."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "bdg", ROOT / "scripts" / "fleet" / "branch_divergence_guard.py")
bdg = importlib.util.module_from_spec(spec)
sys.modules["bdg"] = bdg
spec.loader.exec_module(bdg)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def _git(cwd, *a):
    subprocess.run(["git", "-C", str(cwd), *a], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_default_repos_cover_runtime_checkouts():
    defaults = [__import__("os").path.expanduser(p) for p in bdg.DEFAULT_REPOS]
    assert any(p.endswith("/.hermes/hermes-agent") for p in defaults)
    # bot dir is a git-less deploy target (P6) — must NOT be probed (O-1)
    assert not any(p.endswith("/.hermes/bot") for p in defaults)


def main():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        repo = d / "r"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.email", "t@t")
        _git(repo, "config", "user.name", "t")
        (repo / "a.txt").write_text("a")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "init")
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

        # old unmerged branch (committer date forced into the past)
        _git(repo, "checkout", "-q", "-b", "feat/old")
        (repo / "b.txt").write_text("b")
        _git(repo, "add", "-A")
        env = {"GIT_AUTHOR_DATE": "2020-01-01T00:00:00", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00"}
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "old"],
                       env={**__import__("os").environ, **env}, check=True)
        _git(repo, "checkout", "-q", "main")

        res = bdg.inspect_repo(str(repo), 50, 3, now=time.time())
        issues = bdg.summarize([res], 50)
        check("old_branch_flagged",
              any("feat/old" in i and "not consolidated" in i for i in issues))

        # dirty worktree flagged
        (repo / "dirty.txt").write_text("x")
        res2 = bdg.inspect_repo(str(repo), 50, 3, now=time.time())
        check("dirty_flagged", res2["dirty"] >= 1
              and any("uncommitted" in i for i in bdg.summarize([res2], 50)))

        # missing repo is tolerated
        check("missing_repo", bdg.inspect_repo(str(d / "nope"), 50, 3)["exists"] is False)

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
