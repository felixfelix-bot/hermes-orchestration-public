#!/usr/bin/env python3
"""local_branch_reaper.py — archive-tag then delete merged/closed PR branches.

The fleet accumulates local branches (measured 2026-10-30: 255 in
hermes-orchestration; 47 merged, 208 unmerged). This reaps only branches whose
work is safe: already merged into the default branch, or (opt-in) tied to a
MERGED/CLOSED PR. Every deletion is preceded by an ``archive/<branch>-<date>``
tag, so the tip stays recoverable.

Never touches: master/main, ``state/*``, ``backup/*``, ``rescue/*``,
``archive/*``, maintenance/dependabot/copilot/ci/release/hotfix, or any branch
checked out in a worktree. Unmerged branches are reported, never deleted.

Usage:
  local_branch_reaper.py [--repo PATH] [--base REF] [--apply]
                         [--include-closed-prs] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PROTECTED_EXACT = {"master", "main", "HEAD"}
PROTECTED_PREFIXES = ("state/", "backup/", "rescue/", "archive/",
                      "maintenance", "dependabot/", "copilot/", "ci/",
                      "release/", "hotfix/")


def _run(repo: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(args, 1, "", "")


def is_protected(branch: str) -> bool:
    return branch in PROTECTED_EXACT or branch.startswith(PROTECTED_PREFIXES)


def checked_out(repo: Path) -> set[str]:
    out = _run(repo, "worktree", "list", "--porcelain").stdout
    names = set()
    for line in out.splitlines():
        if line.startswith("branch refs/heads/"):
            names.add(line[len("branch refs/heads/"):])
    return names


def resolve_base(repo: Path, base: str | None) -> str:
    if base:
        return base
    p = _run(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    b = p.stdout.strip()
    if b.startswith("origin/"):
        b = b[len("origin/"):]
    if b and _run(repo, "rev-parse", "--verify", "-q", b).returncode == 0:
        return b
    for cand in ("master", "main"):
        if _run(repo, "rev-parse", "--verify", "-q", cand).returncode == 0:
            return cand
    return "master"


def _gh_pr_state(branch: str) -> str | None:
    """MERGED/CLOSED/OPEN for the branch's most recent PR, or None."""
    try:
        p = subprocess.run(
            ["gh", "pr", "list", "--head", branch, "--state", "all",
             "--limit", "1", "--json", "state"],
            capture_output=True, text=True, timeout=60)
        if p.returncode != 0 or not p.stdout.strip():
            return None
        rows = json.loads(p.stdout)
        return rows[0].get("state") if rows else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def classify(repo: Path, *, base: str | None = None,
             include_closed_prs: bool = False,
             pr_state_fn=_gh_pr_state) -> list[dict]:
    base_ref = resolve_base(repo, base)
    co = checked_out(repo)
    out = _run(repo, "for-each-ref", "--format=%(refname:short)",
               "refs/heads/").stdout
    rows = []
    for branch in [b for b in out.splitlines() if b.strip()]:
        row = {"branch": branch, "base": base_ref, "action": "unique",
               "reason": "unmerged"}
        if is_protected(branch):
            row.update(action="skip", reason="protected")
        elif branch in co:
            row.update(action="skip", reason="checked-out")
        elif _run(repo, "merge-base", "--is-ancestor",
                  f"refs/heads/{branch}", base_ref).returncode == 0:
            row.update(action="archive", reason="merged")
        else:
            cnt = _run(repo, "rev-list", "--count", f"{base_ref}..{branch}")
            try:
                row["unique"] = int(cnt.stdout.strip() or 0)
            except ValueError:
                row["unique"] = 0
            if include_closed_prs:
                st = pr_state_fn(branch)
                if st in ("MERGED", "CLOSED"):
                    row.update(action="archive", reason=f"pr-{st.lower()}")
        rows.append(row)
    return rows


def archive_and_delete(repo: Path, branch: str, *,
                       date: str | None = None) -> str:
    date = date or datetime.now(timezone.utc).strftime("%Y%m%d")
    tag = f"archive/{branch}-{date}"
    p = _run(repo, "tag", "-a", tag, f"refs/heads/{branch}",
             "-m", f"archive {branch} before delete")
    if p.returncode != 0:
        raise RuntimeError(f"tag failed for {branch}: {p.stderr.strip()[:200]}")
    d = _run(repo, "branch", "-D", branch)
    if d.returncode != 0:
        raise RuntimeError(f"delete failed for {branch}: {d.stderr.strip()[:200]}")
    return tag


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repo", default=str(Path.home() / "hermes-orchestration"))
    ap.add_argument("--base", default=None)
    ap.add_argument("--apply", action="store_true",
                    help="archive-tag then delete (default: report only)")
    ap.add_argument("--include-closed-prs", action="store_true",
                    help="also reap branches whose PR is MERGED/CLOSED (needs gh)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    repo = Path(os.path.expanduser(args.repo))
    if not (repo / ".git").exists():
        print(f"local_branch_reaper: not a repo: {repo}", file=sys.stderr)
        return 2
    rows = classify(repo, base=args.base,
                    include_closed_prs=args.include_closed_prs)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["action"]] = counts.get(r["action"], 0) + 1
    deleted = []
    if args.apply:
        for r in rows:
            if r["action"] != "archive":
                continue
            try:
                r["tag"] = archive_and_delete(repo, r["branch"])
                r["action"] = "archived"
                deleted.append(r)
            except RuntimeError as exc:
                r["action"] = "error"
                r["error"] = str(exc)
    if args.json:
        print(json.dumps({"repo": str(repo), "counts": counts,
                          "archived": deleted, "rows": rows}, indent=2))
        return 0
    print(f"local-branch-reaper: {repo} branches={len(rows)} " +
          " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    for r in rows:
        if r["action"] in ("skip",):
            continue
        extra = f" unique={r.get('unique')}" if r["reason"] == "unmerged" else ""
        print(f"  {r['action']:<9} {r['branch']} ({r['reason']}){extra}")
        if r.get("tag"):
            print(f"    -> {r['tag']}")
        if r.get("error"):
            print(f"    error: {r['error']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
