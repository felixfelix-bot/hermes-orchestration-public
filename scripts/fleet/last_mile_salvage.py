#!/usr/bin/env python3
"""last_mile_salvage.py — commit + push a capped-out worker's staged work.

When a worker dies at its turn cap it usually leaves valuable work uncommitted
or committed-but-unpushed. The manager uses this to finish the mechanical
last mile instead of re-dispatching from scratch.

Safety: refuses a path that is not a git worktree, never force-pushes, and only
commits when something is actually staged. ``--dry-run`` prints the plan.

Usage:
  last_mile_salvage.py --worktree ~/worktrees/t_x [--branch B] [--push]
                       [--message M] [--remote origin] [--paths f1 f2]
                       [--no-verify] [--dry-run] [--json]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def git(wt: Path, *args: str, timeout: int = 180) -> tuple[int, str, str]:
    r = subprocess.run(["git", "-C", str(wt), *args],
                       capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


def is_repo(wt: Path) -> bool:
    rc, _, _ = git(wt, "rev-parse", "--git-dir")
    return rc == 0


def current_branch(wt: Path) -> str:
    rc, out, _ = git(wt, "rev-parse", "--abbrev-ref", "HEAD")
    return out if rc == 0 and out and out != "HEAD" else ""


def dirty(wt: Path) -> bool:
    rc, out, _ = git(wt, "status", "--porcelain")
    return rc == 0 and bool(out)


def salvage(worktree, message: str = "salvage: finish capped-out work",
            remote: str = "origin", branch: str | None = None,
            paths: list[str] | None = None, push: bool = False,
            no_verify: bool = False, dry_run: bool = False) -> dict:
    """Stage + commit (if dirty) and optionally push a worktree branch."""
    wt = Path(worktree).expanduser()
    steps: list[str] = []
    result = {"ok": False, "committed": False, "pushed": False,
              "branch": branch or "", "steps": steps, "error": ""}
    if not wt.is_dir():
        result["error"] = f"no such worktree: {wt}"
        return result
    if not is_repo(wt):
        result["error"] = f"not a git repo: {wt}"
        return result
    branch = branch or current_branch(wt)
    result["branch"] = branch

    add_cmd = ["add", "--", *paths] if paths else ["add", "-A"]
    steps.append("git " + " ".join(add_cmd))
    commit_cmd = ["commit", "-m", message] + (["--no-verify"] if no_verify else [])
    push_cmd = ["push", remote, f"HEAD:{branch}"] if branch else []

    if dry_run:
        steps.append("git " + " ".join(commit_cmd))
        if push and push_cmd:
            steps.append("git " + " ".join(push_cmd))
        result["ok"] = True
        return result

    rc, _, err = git(wt, *add_cmd)
    if rc != 0:
        result["error"] = f"git add failed: {err}"
        return result

    # Commit only when something is staged.
    rc, _, _ = git(wt, "diff", "--cached", "--quiet")
    if rc != 0:
        steps.append("git " + " ".join(commit_cmd))
        rc, _, err = git(wt, *commit_cmd)
        if rc != 0:
            result["error"] = f"git commit failed: {err}"
            return result
        result["committed"] = True

    if push and branch:
        steps.append("git " + " ".join(push_cmd))
        rc, _, err = git(wt, *push_cmd)
        if rc != 0:
            result["error"] = f"git push failed: {err}"
            return result
        result["pushed"] = True

    result["ok"] = True
    return result


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--message", default="salvage: finish capped-out work")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--branch")
    ap.add_argument("--paths", nargs="*")
    ap.add_argument("--push", action="store_true")
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    res = salvage(args.worktree, message=args.message, remote=args.remote,
                  branch=args.branch, paths=args.paths, push=args.push,
                  no_verify=args.no_verify, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(res))
    else:
        tag = "OK" if res["ok"] else "FAIL"
        print(f"salvage[{res['branch'] or '?'}] {tag} "
              f"committed={res['committed']} pushed={res['pushed']}"
              + (f" error={res['error']}" if res["error"] else ""))
        for s in res["steps"]:
            print(f"  {s}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
