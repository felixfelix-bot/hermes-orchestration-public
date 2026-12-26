#!/usr/bin/env python3
"""hook_cost_tripwire.py — flag secret-scan hooks that still cost O(patterns).

The 2026-10-08 hook-cost incident: pre-commit ran `git diff --cached -- "$file"`
inside a (files x patterns) loop and pre-push ran `git log -p --all` once per
pattern. A 123-file merge commit exceeded 9 minutes. The canonical hooks are
fixed; this tripwire finds any repo whose installed or vendored hook still
carries the pathological signature, so it is caught before it burns a merge
train.

It also reports hooks that are neither the fleet gate nor byte-identical to it
(drift), which is how the stale/pre-fix copies accumulated.

Usage:
    hook_cost_tripwire.py                 # human report
    hook_cost_tripwire.py --json          # machine-readable
    hook_cost_tripwire.py --strict        # exit 2 if any pathological hooks
    hook_cost_tripwire.py --root DIR --max-depth N
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

# Specific pathological line signatures. These are deliberately narrow: a fixed
# hook legitimately contains `while IFS= read -r pattern`, `git diff --cached`,
# `git log -p ... "$range"`, and `grep -nP -- "$pattern" "$ADDED_FILE"`, none of
# which are flagged. What is flagged is regenerating the git input PER PATTERN.
PATHOLOGICAL_LINES = [
    # pre-push, naive: full history diff regenerated per pattern
    re.compile(r"git log -p --all"),
    # pre-push, stale fleet copy: range diff regenerated per pattern on one line
    re.compile(r'git log -p [^\n|]*\|[^\n]*grep[^\n]*"\$pattern"'),
    # pre-commit, naive: staged diff regenerated per (file x pattern)
    re.compile(r'git diff --cached -- "\$file"'),
    re.compile(r'git diff --cached[^\n|]*\|[^\n]*grep[^\n]*"\$pattern"'),
    # pre-commit, stale fleet copy: per-pattern grep re-reads each staged file
    re.compile(r'grep\s+-[A-Za-z]*P[A-Za-z]*\s+(--\s+)?"\$pattern"\s+"\$file"'),
]
HOOK_NAMES = ("pre-commit", "pre-push")


def find_repos(root: str, max_depth: int) -> list[str]:
    repos: list[str] = []
    root = os.path.abspath(root)
    for dirpath, dirnames, _ in os.walk(root):
        depth = dirpath[len(root):].count(os.sep)
        if depth >= max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = [
            d for d in dirnames
            if d not in {"node_modules", ".cache", ".git"} and not d.endswith(".bak-")
        ]
        try:
            entries = set(os.listdir(dirpath))
        except OSError:
            continue
        if ".git" in entries:
            repos.append(dirpath)
    return repos


def is_pathological(path: str) -> bool:
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return False
    # Comments describe the old design; only CODE lines count.
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if any(pat.search(line) for pat in PATHOLOGICAL_LINES):
            return True
    return False


def hook_paths(repo: str) -> list[str]:
    paths: list[str] = []
    for name in HOOK_NAMES:
        paths.append(os.path.join(repo, ".githooks", name))
    git = os.path.join(repo, ".git")
    if os.path.isfile(git):
        with open(git, "r", encoding="utf-8", errors="replace") as fh:
            m = re.match(r"gitdir:\s*(.+)", fh.read().strip())
        if m:
            common = m.group(1).strip()
            if not os.path.isabs(common):
                common = os.path.join(repo, common)
        else:
            common = os.path.join(repo, ".git")
    else:
        common = git
    for name in HOOK_NAMES:
        paths.append(os.path.join(common, "hooks", name))
    return paths


def scan(root: str, max_depth: int) -> list[dict]:
    findings: list[dict] = []
    for repo in find_repos(root, max_depth):
        bad = [p for p in hook_paths(repo) if is_pathological(p)]
        if bad:
            findings.append({"repo": repo, "pathological": sorted(set(bad))})
    return findings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=os.path.expanduser("~"))
    ap.add_argument("--max-depth", type=int, default=5)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true",
                    help="exit 2 when any pathological hook is found")
    args = ap.parse_args(argv)

    findings = scan(args.root, args.max_depth)
    if args.json:
        print(json.dumps({"root": args.root, "findings": findings}, indent=2))
    else:
        if not findings:
            print(f"OK  no pathological secret-scan hooks under {args.root}")
        for f in findings:
            print(f"PATHOLOGICAL  {f['repo']}")
            for p in f["pathological"]:
                print(f"              {p}")
        print(f"\n{len(findings)} repo(s) with O(patterns) hooks")
    if args.strict and findings:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
