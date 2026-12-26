#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fleet_repo_layout_reconcile.py — keep `$HOME/repos/<name>` resolvable when the
canonical checkout lives in the shared repo dir (`/data/repos`).

Why (2026-10-18)
----------------
The node-f home migration (2026-10-16) rebuilt `~/repos` with REAL CLONES of one
repo set, while 17 other canonical checkouts stayed in `/data/repos`. Manager
scripts resolve `Path.home()/"repos"/"<repo>"` — a documented layout (see
`cross-host-work-handover/references/post-migration-long-tail.md`) — so for
those repos the path simply did not resolve. The failures surfaced as operator-
facing alarms from `no_agent` crons:

  * `work-and-apartment-open-items`  -> "data file missing .../open-items.json"
  * `work-and-apartment-deadlines`   -> "data file missing .../deadlines.json"

Both were the same carrier: a *layout* divergence, not a bad script. The script
was correct, the repo existed, and only the path under `$HOME/repos` was gone.

A one-off `ln -s` fixes a single host until the next rebuild drops it again, so
reconcile is idempotent and run from cron: for every directory in the shared
repo dir with no `$HOME/repos` counterpart, create the symlink. It NEVER
deletes, never replaces a real checkout (a directory wins over a symlink), and
never touches a repo that already resolves.

Silent + exit 0 when there is nothing to link (the no_agent contract).

Usage:
    fleet_repo_layout_reconcile.py            # link what is missing
    fleet_repo_layout_reconcile.py --dry-run  # report only
    fleet_repo_layout_reconcile.py --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
HOME_REPOS = HOME / "repos"
SHARED_REPOS = Path(os.environ.get("FLEET_SHARED_REPO_DIR") or "/data/repos")


def reconcile(home_repos: Path = HOME_REPOS, shared: Path = SHARED_REPOS,
              dry_run: bool = False) -> list[dict]:
    """Return the actions taken (or that would be taken). Pure apart from the link.

    A repo is skipped when ``$HOME/repos/<name>`` already exists in ANY form —
    including a real clone (which must win) or a symlink pointing anywhere.
    """
    actions: list[dict] = []
    if not shared.is_dir():
        return actions
    if not home_repos.is_dir():
        if dry_run:
            return actions
        home_repos.mkdir(parents=True, exist_ok=True)

    for src in sorted(shared.iterdir()):
        name = src.name
        if name.startswith("."):
            continue
        if not src.is_dir():
            continue
        dest = home_repos / name
        # lexists: a symlink counts as present even when its target is gone,
        # so we report a dangling link instead of silently replacing it.
        if os.path.lexists(dest):
            if dest.is_symlink() and not dest.exists():
                actions.append({"repo": name, "action": "dangling", "target": str(src)})
            continue
        actions.append({"repo": name, "action": "dry-run" if dry_run else "linked",
                        "target": str(src)})
        if not dry_run:
            dest.symlink_to(src, target_is_directory=True)
    return actions


def missing_expected(expected: list[str], home_repos: Path = HOME_REPOS,
                     shared: Path = SHARED_REPOS) -> list[str]:
    """Declared repos that resolve in NO supported layout.

    A declared repo the node cannot see is the 2026-10-18 failure: better a red
    converge than a silent cron alarm at 19:00. ``Path.exists()`` follows
    symlinks, so a dangling ``$HOME/repos`` link counts as ABSENT — which is the
    honest answer.
    """
    out = []
    for name in expected:
        if (home_repos / name).exists() or (shared / name).exists():
            continue
        out.append(name)
    return out


# A declaration lists DURABLE checkouts. These prefixes are scratch/worktree
# artifacts that legitimately appear and vanish on a busy node, so parity must not
# report them as undeclared drift.
_SCRATCH_RE = re.compile(
    r"(^\.|market-wt-|market-pr|market-base-check|pr\d+-push|base-check$"
    r"|\.pre-fleet-|^_scrub|^_seed|^_pre|^mirrors$|^tmp)")


def durable_repos(base: Path) -> list[str]:
    """Repo-ish directories under `base` that a declaration should account for."""
    if not base.is_dir():
        return []
    out = []
    for entry in sorted(base.iterdir()):
        if not entry.is_dir():
            continue
        if _SCRATCH_RE.search(entry.name):
            continue
        # Require a real git checkout: `.git` may be a dir OR a file (worktree).
        entry_git = entry / ".git"
        if entry_git.exists():
            out.append(entry.name)
    return out


def parity(expected: list[str], home_repos: Path = HOME_REPOS,
           shared: Path = SHARED_REPOS) -> dict:
    """Compare the DECLARATION against what is actually on disk.

    Two directions, deliberately treated differently:

      * undeclared — on disk but not declared. This is ordinary drift: a new repo
        gets cloned and nobody updates host_vars. Reported as a WARNING, never a
        failure, or every legitimately-new clone turns the fleet red.
      * missing — declared but resolvable nowhere. That is the 2026-10-18 failure
        mode and stays a hard failure (see ``missing_expected``).

    Scratch directories (worktrees, PR checkouts, scrubs) are excluded: they are
    not durable state and would make parity useless noise.
    """
    on_disk = set(durable_repos(home_repos)) | set(durable_repos(shared))
    declared = set(expected)
    return {
        "declared": len(declared),
        "on_disk": len(on_disk),
        "undeclared": sorted(on_disk - declared),
        "missing": missing_expected(sorted(declared), home_repos, shared),
    }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--home-repos", default=str(HOME_REPOS))
    ap.add_argument("--shared", default=str(SHARED_REPOS))
    # --check: verify a DECLARED repo set resolves (used by role 93 so the
    # check lives in tested Python instead of fragile Jinja set arithmetic).
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--expected", default="",
                    help="comma-separated declared repo names (with --check)")
    # --parity: compare the DECLARATION against what is on disk. Off by default so
    # the nightly reconcile stays silent; the converge (role 93) turns it on.
    ap.add_argument("--parity", action="store_true")
    ap.add_argument("--strict-parity", action="store_true",
                    help="treat undeclared repos as an error too")
    args = ap.parse_args(argv)

    if args.check or args.parity:
        expected = [n.strip() for n in args.expected.split(",") if n.strip()]
        miss = missing_expected(expected, Path(args.home_repos), Path(args.shared))
        rep = parity(expected, Path(args.home_repos), Path(args.shared)) if args.parity else None
        if args.json:
            print(json.dumps({"expected": len(expected), "missing": miss,
                              **(rep or {})}, indent=1))
        else:
            if miss:
                print(f"repo-layout: declared repo(s) resolve in no layout: "
                      f"{', '.join(miss)} (looked in {args.home_repos} and {args.shared}) "
                      "— migrate the repo to this node, or remove it from the declaration")
            if rep and rep["undeclared"]:
                print(f"repo-layout: {len(rep['undeclared'])} repo(s) on disk but NOT declared "
                      f"in host_vars — add them to the declaration so the next migration "
                      f"has a checklist: {', '.join(rep['undeclared'])}")
        if miss:
            return 1
        if args.strict_parity and rep and rep["undeclared"]:
            return 1
        return 0

    actions = reconcile(Path(args.home_repos), Path(args.shared), args.dry_run)

    if args.json:
        print(json.dumps(actions, indent=1, ensure_ascii=False))
        return 0

    # Quiet unless something changed or a link is broken.
    for a in actions:
        if a["action"] == "dangling":
            print(f"repo-layout: dangling symlink {a['repo']} -> {a['target']} "
                  "(target missing; relink or remove)")
    linked = [a for a in actions if a["action"] in ("linked", "dry-run")]
    if linked and not args.dry_run:
        print(f"repo-layout: linked {len(linked)} repo(s) into $HOME/repos: "
              + ", ".join(a["repo"] for a in linked))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
