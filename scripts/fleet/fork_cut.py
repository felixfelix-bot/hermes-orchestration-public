#!/usr/bin/env python3
"""fork_cut.py - regenerate the fleet fork's default branch from a pinned
upstream base plus a thin patch series (ADR-024).

    fork/main == <pinned upstream SHA> + patches/hermes-agent/*.patch

Safe by default: applies the series in a scratch worktree and moves a local
branch; it does NOT push unless --push is given. When --push is used it first
records a pre-cut backup branch + tag and then pushes with --force-with-lease.

Usage:
  fork_cut.py --repo ~/.hermes/hermes-agent \
              --base upstream-cut-20261008 \
              --patches ~/hermes-orchestration/patches/hermes-agent \
              --branch cut/fork-main-20261008 \
              [--remote fork] [--push] [--allow-dirty] [--dry-run]

Exit codes: 0 ok, 1 usage/state error, 2 a patch failed to apply.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def run(args: list[str], cwd: str | None = None, check: bool = True,
        capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, check=check,
                          text=True, capture_output=capture)


def git(repo: str, *args: str, check: bool = True,
        capture: bool = True) -> subprocess.CompletedProcess:
    return run(["git", "-C", repo, *args], check=check, capture=capture)


def rev(repo: str, ref: str) -> str | None:
    p = git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
    return p.stdout.strip() if p.returncode == 0 and p.stdout.strip() else None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=os.path.expanduser("~/.hermes/hermes-agent"))
    ap.add_argument("--base", required=True, help="pinned upstream SHA/tag")
    ap.add_argument("--patches", required=True, help="dir of *.patch (sorted)")
    ap.add_argument("--branch", required=True, help="branch to (re)create")
    ap.add_argument("--remote", default="fork")
    ap.add_argument("--push", action="store_true",
                    help="force-with-lease push <branch>:main after success")
    ap.add_argument("--allow-dirty", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    repo = os.path.realpath(os.path.expanduser(args.repo))
    if not Path(repo, ".git").exists():
        print(f"error: {repo} is not a git checkout", file=sys.stderr)
        return 1

    if not args.allow_dirty:
        st = git(repo, "status", "--porcelain", "--untracked-files=no").stdout
        if st.strip():
            print("error: checkout is dirty; commit/stash or pass --allow-dirty",
                  file=sys.stderr)
            print(st, file=sys.stderr)
            return 1

    base = rev(repo, args.base)
    if not base:
        print(f"error: base ref not found: {args.base}", file=sys.stderr)
        return 1

    pdir = Path(os.path.expanduser(args.patches))
    # Only the NUMBERED thin-patch series is applied (ADR-024). Non-numbered
    # files in the dir (e.g. buzz-hermes-interop.patch) are auxiliary and are
    # applied separately; including them here breaks the cut when they are
    # written against a different base.
    all_patches = sorted(pdir.glob("*.patch"))
    patches = sorted(str(p) for p in all_patches if p.name[:4].isdigit())
    skipped = sorted(p.name for p in all_patches if not p.name[:4].isdigit())
    if skipped:
        print(f"note    : skipping non-series patch(es): {', '.join(skipped)}")
    if not patches:
        print(f"error: no numbered *.patch files under {pdir}", file=sys.stderr)
        return 1

    print(f"repo    : {repo}")
    print(f"base    : {args.base} ({base[:12]})")
    print(f"patches : {len(patches)} from {pdir}")
    print(f"branch  : {args.branch}")
    if args.dry_run:
        for p in patches:
            print(f"  would apply {os.path.basename(p)}")
        print("dry-run: no changes made")
        return 0

    # Pre-cut backup for any force-push.
    today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d")
    cur = rev(repo, f"refs/remotes/{args.remote}/main") or rev(repo, "main")
    if cur:
        bbr = f"backup/fork-main-pre-cut-{today}"
        btg = f"pre-cut-{today}"
        git(repo, "branch", "-f", bbr, cur)
        git(repo, "tag", "-f", btg, cur)
        # Bundles go to ~/.hermes/quarantine (a real dir; ~/.hermes/backups is a
        # symlink to an external offload mount that may be absent -> mkdir fails).
        bundle_dir = Path(os.path.expanduser("~/.hermes/quarantine"))
        bundle_dir.mkdir(parents=True, exist_ok=True)
        bundle = bundle_dir / f"hermes-agent-pre-cut-{today}.bundle"
        rb = git(repo, "bundle", "create", str(bundle), bbr, check=False)
        bundle_note = (str(bundle) if rb.returncode == 0
                       else f"(bundle skipped: {(rb.stderr or '').strip()[:80]})")
        print(f"backup  : {bbr} / {btg} / {bundle_note}")

    wt = tempfile.mkdtemp(prefix="fork_cut_")
    ok = False
    try:
        git(repo, "worktree", "add", "--detach", wt, base)
        for p in patches:
            r = git(wt, "am", "--3way", p, check=False)
            if r.returncode != 0:
                git(wt, "am", "--abort", check=False)
                print(f"error: failed to apply {os.path.basename(p)}",
                      file=sys.stderr)
                print(r.stderr or r.stdout, file=sys.stderr)
                return 2
        head = rev(wt, "HEAD")
        n = git(wt, "rev-list", "--count", f"{base}..HEAD").stdout.strip()
        git(repo, "branch", "-f", args.branch, head)
        print(f"result  : {args.branch} = {head[:12]} (+{n} commits)")
        ok = True
    finally:
        git(repo, "worktree", "remove", "--force", wt, check=False)
        shutil.rmtree(wt, ignore_errors=True)

    if ok and args.push:
        r = git(repo, "push", "--force-with-lease", args.remote,
                f"{args.branch}:main", check=False)
        sys.stdout.write(r.stdout)
        if r.returncode != 0:
            print(r.stderr, file=sys.stderr)
            print("error: push failed (backup refs remain)", file=sys.stderr)
            return 1
        print(f"pushed  : {args.remote}/main <- {args.branch}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
