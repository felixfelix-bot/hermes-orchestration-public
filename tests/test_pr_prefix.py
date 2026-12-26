#!/usr/bin/env python3
"""PR branch `pr/` prefix tests (D-134)."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "git"
CONSOLIDATE = HERE / "consolidate-branch.sh"
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def _git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True)


def main():
    with tempfile.TemporaryDirectory() as d:
        repo = Path(d) / "fork"
        repo.mkdir()
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], env=env)
        (repo / "f.txt").write_text("x")
        _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "init")
        _git(repo, "branch", "my-fix")
        _git(repo, "checkout", "-q", "my-fix")
        _git(repo, "remote", "add", "origin", "https://github.com/thirdparty/repo.git")
        r = subprocess.run(["bash", str(CONSOLIDATE), str(repo), "my-fix", "--dry-run"],
                           capture_output=True, text=True, env=env)
        out = r.stdout + r.stderr
        check("consolidate_exit0", r.returncode == 0)
        check("consolidate_fork", "role=fork" in out)
        check("consolidate_pr_prefix", "-> pr/my-fix" in out)

    hp = HERE / "make-pr-branch.sh"
    check("helper_exists", hp.is_file())
    txt = hp.read_text()
    check("helper_origin_pr", "origin" in txt and "pr/" in txt)
    check("helper_ngit", "ngit" in txt)
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
