#!/usr/bin/env python3
"""check_pr_scope.py — assert a PR branch carries only its own commits and stays in scope.

WHY (incident 2026-10-09): two PRs (#434, #435) were cut from worktrees created
with no start point, so they branched off the primary clone's checkout — which
happened to be another OPEN PR (#431). Each PR silently carried #431's foreign
commits (a state-health role change + an 88-file sweep), caught only by a human
eyeballing `gh pr diff`. This gate makes the machine catch it.

CHECKS
  1. FOREIGN COMMITS — every commit in <base>..<branch> must not be reachable
     from any OTHER ref in the repo (local heads + origin remotes). A commit
     present on both the PR branch and another branch is foreign.
  2. SCOPE — `git diff --name-only <base>...<branch>`: if --allow globs are
     given, every changed path must match one; --max-files (default 25) is a
     coarse tripwire always applied.

Usage:
  check_pr_scope.py [--repo DIR] [--branch B] [--base origin/master]
                    [--allow GLOB]... [--max-files N] [--cron] [--json]

  --repo    repository to inspect (default: cwd)
  --branch  branch to check (default: the repo's current branch)
  --base    base ref (default: origin/master)
  --allow   fnmatch glob a changed path must match (repeatable). When omitted,
            only the --max-files tripwire applies.
  --cron    anomaly-only watchdog mode: print NOTHING when clean (pure
            silence); findings + `pr_scope_check: fail` when dirty.
  --json    always print a JSON object (branch, base, commits, foreign,
            out_of_scope, changed_files, findings, ok) regardless of --cron.

Exit codes: 0 = clean; 1 = dirty; 2 = usage / git error.

INTENTIONAL STACKS: a branch deliberately stacked on another PR's branch will
correctly report that parent's commits as FOREIGN against origin/master. That is
the right default (silence+wrong-base is the bug being fixed), but a stack is a
known-parent case, so pass `--base <parent-branch>` to assert the stack's own
scope instead. Never widen the ref exclusion to make a foreign commit disappear.

The decision logic lives in the PURE analyze() function so unit tests need no
git repo; everything else is a thin shell around it.
"""

import argparse
import fnmatch
import json
import os
import subprocess
import sys

DEFAULT_MAX_FILES = 25


class Finding(object):
    """One machine-checkable problem with the PR branch."""

    def __init__(self, kind, message):
        self.kind = kind          # FOREIGN | OUT-OF-SCOPE | TOO-MANY-FILES
        self.message = message

    def __repr__(self):
        return self.message

    def __eq__(self, other):
        return isinstance(other, Finding) and (self.kind, self.message) == (other.kind, other.message)


def analyze(mine, others, changed, allow, max_files):
    """PURE decision function — no git, no I/O.

    mine:    list[(sha, subject)] commits unique to the PR branch vs base
    others:  dict[ref, set[sha]] commits unique to each other ref vs base
    changed: list[str] paths changed vs base (three-dot diff)
    allow:   list[str] fnmatch globs; empty list = no path filter requested
    max_files: int tripwire
    Returns a list[Finding] (empty == clean).
    """
    findings = []
    mine_shas = {sha for sha, _ in mine}
    subjects = dict(mine)

    # Aggregate every ref that carries the same foreign commit into ONE finding.
    # The same branch normally appears twice — refs/heads/<b> and
    # refs/remotes/origin/<b> — and emitting one line per ref is pure noise: a
    # single stray commit printed twice reads like two separate problems.
    foreign_refs = {}
    for ref in sorted(others):
        for sha in sorted(mine_shas & set(others[ref])):
            foreign_refs.setdefault(sha, []).append(ref)
    for sha in sorted(foreign_refs):
        findings.append(Finding(
            "FOREIGN",
            "FOREIGN: %s %s — also on %s (PR branch carries another branch's commit)"
            % (sha[:9], subjects.get(sha, ""), ", ".join(foreign_refs[sha]))))
    for path in changed:
        if allow and not any(fnmatch.fnmatch(path, glob) for glob in allow):
            findings.append(Finding(
                "OUT-OF-SCOPE",
                "OUT-OF-SCOPE: %s (not matched by any --allow glob)" % path))
    if len(changed) > max_files:
        findings.append(Finding(
            "TOO-MANY-FILES",
            "TOO-MANY-FILES: %d changed files > --max-files %d" % (len(changed), max_files)))
    return findings


# --- thin git shell -----------------------------------------------------------


def _git(repo, *args, check=True):
    cmd = ["git", "-C", repo] + list(args)
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError("git %s failed (rc=%d): %s"
                           % (" ".join(args), proc.returncode, proc.stderr.strip()))
    return proc


def _log_pairs(repo, rev_range):
    """[(sha, subject)] for a rev range, split on a unit separator."""
    out = _git(repo, "log", "--pretty=format:%H%x1f%s", rev_range).stdout
    pairs = []
    for line in out.splitlines():
        if "\x1f" in line:
            sha, subject = line.split("\x1f", 1)
            pairs.append((sha, subject))
    return pairs


def _rev_set(repo, rev_range):
    return set(_git(repo, "rev-list", rev_range).stdout.split())


def current_branch(repo):
    out = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if out == "HEAD":
        raise RuntimeError("repo %s is detached; pass --branch explicitly" % repo)
    return out


def collect(repo, branch, base):
    """Gather mine/others/changed via git. Raises RuntimeError on bad refs."""
    _git(repo, "rev-parse", "--verify", "--quiet", "%s^{commit}" % base)
    if _git(repo, "rev-parse", "--verify", "--quiet", "%s^{commit}" % branch, check=False).returncode != 0:
        raise RuntimeError("branch ref not found in %s: %s" % (repo, branch))

    mine = _log_pairs(repo, "%s..%s" % (base, branch))

    excluded = set()
    for name in (branch, base, "master", "main", "HEAD"):
        excluded.add(name)
        excluded.add(name.replace("origin/", "", 1))
        excluded.add("origin/" + name.replace("origin/", "", 1))

    others = {}
    for ref in _git(repo, "for-each-ref", "--format=%(refname:short)",
                    "refs/heads", "refs/remotes/origin").stdout.split():
        if ref in excluded:
            continue
        # Cheap prefilter: refs that add nothing over base cannot overlap.
        if _git(repo, "rev-list", "--count", "%s..%s" % (base, ref), check=False).stdout.strip() == "0":
            continue
        others[ref] = _rev_set(repo, "%s..%s" % (base, ref))

    changed = [l for l in _git(repo, "diff", "--name-only", "%s...%s" % (base, branch)).stdout.splitlines() if l]
    return mine, others, changed


def main(argv=None):
    ap = argparse.ArgumentParser(description="assert a PR branch carries only its own commits and stays in scope")
    ap.add_argument("--repo", default=os.getcwd(), help="repository (default: cwd)")
    ap.add_argument("--branch", default=None, help="branch to check (default: current branch)")
    ap.add_argument("--base", default="origin/master", help="base ref (default: origin/master)")
    ap.add_argument("--allow", action="append", default=[], metavar="GLOB",
                    help="fnmatch glob every changed path must match (repeatable)")
    ap.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES,
                    help="coarse tripwire on changed-file count (default %d)" % DEFAULT_MAX_FILES)
    ap.add_argument("--cron", action="store_true",
                    help="anomaly-only mode: print NOTHING when clean")
    ap.add_argument("--json", action="store_true", help="always print a JSON report")
    args = ap.parse_args(argv)

    try:
        branch = args.branch or current_branch(args.repo)
        mine, others, changed = collect(args.repo, branch, args.base)
    except RuntimeError as exc:
        sys.stderr.write("check_pr_scope: ERROR: %s\n" % exc)
        return 2

    findings = analyze(mine, others, changed, args.allow, args.max_files)
    ok = not findings

    if args.json:
        print(json.dumps({
            "branch": branch,
            "base": args.base,
            "commits": len(mine),
            "foreign": [f.message for f in findings if f.kind == "FOREIGN"],
            "out_of_scope": [f.message.split(": ", 1)[1].split(" (")[0] for f in findings if f.kind == "OUT-OF-SCOPE"],
            "changed_files": len(changed),
            "findings": [f.message for f in findings],
            "ok": ok,
        }, indent=2))
        return 0 if ok else 1

    if ok:
        if not args.cron:
            print("pr_scope: %s vs %s — %d commit(s), %d file(s) changed"
                  % (branch, args.base, len(mine), len(changed)))
            print("pr_scope_check: pass")
        return 0

    if not args.cron:
        print("pr_scope: %s vs %s — %d commit(s), %d file(s) changed"
              % (branch, args.base, len(mine), len(changed)))
    for f in findings:
        print(f.message)
    print("pr_scope_check: fail")
    return 1


if __name__ == "__main__":
    sys.exit(main())
