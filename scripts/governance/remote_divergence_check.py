#!/usr/bin/env python3
"""remote_divergence_check.py — mirrors must never be ahead of the hub.

The fleet keeps several remotes: router deploy mirrors, a node-b bare repo, and
GitHub. Any of them may be *behind* the canonical hub; that is a stale mirror and
is reported, not failed. None may be *ahead*: a mirror carrying commits the hub
lacks is a second line of history, and "which tree is real" stops being
answerable. That is exactly how PR #1 was opened against a July snapshot while
the real router tree lived on a different lineage.

Usage:
    remote_divergence_check.py [--repo PATH] [--canonical REMOTE]
                               [--branch NAME] [--remotes a,b,c] [--json]

Exit codes:
    0  no divergence (mirrors equal or behind)
    1  at least one mirror is ahead of the canonical hub
    2  the canonical ref is missing, so no verdict can be given

Report-only: this never mutates a repository.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field

DEFAULT_CANONICAL = os.environ.get("HERMES_CANONICAL_REMOTE", "github")
DEFAULT_BRANCH = os.environ.get("HERMES_CANONICAL_BRANCH", "master")


def _git(repo: str, *args: str, timeout: int = 30) -> str:
    """Run git and return stripped stdout, or "" when the command fails."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo, *args], capture_output=True, text=True,
            timeout=timeout, stdin=subprocess.DEVNULL)
    except Exception:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


@dataclass(frozen=True)
class RemoteState:
    remote: str
    ref: str
    ahead: int      # commits on <remote>/<branch> absent from the hub -> divergence
    behind: int     # commits on the hub absent from <remote>/<branch> -> stale mirror


@dataclass
class Report:
    canonical_ref: str
    states: list[RemoteState] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def divergent(self) -> list[RemoteState]:
        return [s for s in self.states if s.ahead > 0]

    @property
    def ok(self) -> bool:
        return not self.divergent


def evaluate_counts(canonical_ref: str,
                    counts: dict[str, tuple[int, int]]) -> list[RemoteState]:
    """Build RemoteStates from {remote: (ahead, behind)}. Pure."""
    return [
        RemoteState(remote=remote, ref=f"{remote}/{canonical_ref.split('/', 1)[1]}",
                    ahead=ahead, behind=behind)
        for remote, (ahead, behind) in sorted(counts.items())
    ]


def _branch_of(canonical_ref: str) -> str:
    return canonical_ref.split("/", 1)[1] if "/" in canonical_ref else canonical_ref


def _ref_exists(repo: str, ref: str) -> bool:
    return bool(_git(repo, "rev-parse", "--verify", "-q", ref))


def _configured_remotes(repo: str) -> list[str]:
    out = _git(repo, "remote")
    return [r for r in out.splitlines() if r.strip()] if out else []


def check_repo(repo: str, canonical: str = DEFAULT_CANONICAL,
               branch: str = DEFAULT_BRANCH,
               remotes: list[str] | None = None) -> Report:
    """Inspect *repo* and return a Report. Never mutates.

    Raises SystemExit(2) when the canonical ref has not been fetched — an absent
    hub ref is not evidence of health.
    """
    canonical_ref = f"{canonical}/{branch}"
    if not _ref_exists(repo, canonical_ref):
        print(f"remote_divergence: canonical ref {canonical_ref!r} is missing in "
              f"{repo}; fetch the hub before judging mirrors", file=sys.stderr)
        raise SystemExit(2)

    candidates = remotes if remotes is not None else _configured_remotes(repo)
    states: list[RemoteState] = []
    skipped: list[str] = []
    for remote in candidates:
        if remote == canonical:
            continue
        ref = f"{remote}/{branch}"
        if not _ref_exists(repo, ref):
            skipped.append(remote)
            continue
        raw = _git(repo, "rev-list", "--left-right", "--count",
                   f"{canonical_ref}...{ref}")
        try:
            behind, ahead = (int(x) for x in raw.split())
        except (ValueError, TypeError):
            skipped.append(remote)
            continue
        states.append(RemoteState(remote=remote, ref=ref, ahead=ahead, behind=behind))
    return Report(canonical_ref=canonical_ref, states=states, skipped=skipped)


def _print_report(report: Report) -> None:
    print(f"canonical: {report.canonical_ref}")
    for s in report.states:
        mark = "DIVERGENT" if s.ahead else "ok"
        print(f"  {mark:<9} {s.ref:<26} ahead={s.ahead:<5} behind={s.behind}")
    for remote in report.skipped:
        print(f"  skipped   {remote} (ref not fetched)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    parser.add_argument("--canonical", default=DEFAULT_CANONICAL)
    parser.add_argument("--branch", default=DEFAULT_BRANCH)
    parser.add_argument("--remotes", default="",
                        help="comma-separated; default is every configured remote")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    remotes = [r.strip() for r in args.remotes.split(",") if r.strip()] or None
    report = check_repo(args.repo, args.canonical, args.branch, remotes)

    if args.json:
        print(json.dumps({
            "canonical": report.canonical_ref,
            "ok": report.ok,
            "states": [s.__dict__ for s in report.states],
            "skipped": report.skipped,
        }, indent=2))
    else:
        _print_report(report)

    if not report.ok:
        names = ", ".join(f"{s.remote} (+{s.ahead})" for s in report.divergent)
        print(f"remote_divergence: FAIL — mirror(s) ahead of the hub: {names}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
