#!/usr/bin/env python3
"""fleet_home_repo_guard.py — flag a $HOME that is a git worktree or carries
credentials embedded in a remote URL.

Landmine class (2026-10-06): on node-a, `/home/fleet/.git` was a symlink to
a worktree gitdir, so the entire home directory was a git worktree. Any tooling
doing `git add -A` from `$HOME` could commit the home tree into a market repo.
Separately, several `remote.<name>.url` values contained plaintext
`x-access-token:ghp_...@` GitHub PATs, which a `git remote -v`/config dump leaks.

Silent + exit 0 when clean; one operator line per finding, exit 1 otherwise.
Pure stdlib, zero tokens.

Usage: fleet_home_repo_guard.py [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
TOKEN_RE = re.compile(r"(x-access-token:|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_)")


def _git(args: list[str], cwd: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(cwd)] + args,
                              capture_output=True, text=True, timeout=15).stdout
    except Exception:
        return ""


def evaluate(home: Path, is_repo: bool, remote_urls: list[str]) -> list[str]:
    """Return problem lines. Pure — safe to unit-test."""
    problems: list[str] = []
    gitdir = home / ".git"
    if is_repo or gitdir.exists() or gitdir.is_symlink():
        problems.append(
            f"{home} is a git worktree (.git present) — `git add -A` from $HOME "
            "can commit the home tree; unlink $HOME/.git and keep the repo in "
            "its own directory")
    for url in remote_urls:
        if TOKEN_RE.search(url):
            problems.append(
                "a git remote URL embeds a credential (x-access-token/ghp_…) — "
                "scrub it and use a credential helper")
            break
    return problems


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    is_repo = _git(["rev-parse", "--is-inside-work-tree"], HOME).strip() == "true"
    urls = []
    if is_repo:
        for line in _git(["config", "--get-regexp", r"remote\..*\.url"], HOME).splitlines():
            urls.append(line.split(None, 1)[1] if " " in line else line)
    problems = evaluate(HOME, is_repo, urls)

    if args.json:
        print(json.dumps({"home": str(HOME), "is_repo": is_repo,
                          "problems": problems}, indent=1))
    else:
        for p in problems:
            print(f"HOME-REPO-GUARD: {p}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
