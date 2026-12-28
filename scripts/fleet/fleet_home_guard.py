#!/usr/bin/env python3
"""fleet_home_guard.py — detect + purge leaked fake HOME dirs under worktrees.

Root cause (2026-09-13): an mre-ci test exported
``HOME=$HOME/worktrees/mre-ci-fakehome``; a manager cron child inherited it and
``hermes kanban`` resolved ``~`` there, creating a phantom
``<fakehome>/.hermes/bot/zai_usage.db`` and failing to see real boards.

This guard:
  * warns loudly (stderr, and stdout for cron delivery) when the CURRENT
    process ``HOME`` is itself inside a worktrees directory;
  * removes ``<worktrees>/<name>/.hermes`` fake homes whose ``<name>`` looks
    like a test artifact (``fake``/``ci-``/``mre-ci``) and which is NOT a git
    worktree root;
  * prints nothing and exits 0 when clean (safe for a no-agent watchdog cron).

Usage:
  fleet_home_guard.py [--dry-run] [--worktrees DIR]
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
FAKE_HINTS = ("fake", "mre-ci", "ci-")


def _is_git_worktree(p: Path) -> bool:
    if (p / ".git").exists():
        return True
    try:
        r = subprocess.run(["git", "-C", str(p), "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True, timeout=10)
        return r.returncode == 0 and r.stdout.strip() == "true"
    except Exception:
        return False


def looks_fake(name: str) -> bool:
    low = name.lower()
    return any(h in low for h in FAKE_HINTS)


def find_fake_homes(worktrees: Path) -> list[Path]:
    """Return <worktrees>/<x>/.hermes dirs that are test artifacts."""
    out: list[Path] = []
    if not worktrees.is_dir():
        return out
    for child in sorted(worktrees.iterdir()):
        hermes = child / ".hermes"
        if not hermes.is_dir():
            continue
        if looks_fake(child.name) and not _is_git_worktree(child):
            out.append(hermes)
    return out


def home_is_leaked(home: Path, worktrees: Path) -> bool:
    try:
        home.resolve().relative_to(worktrees.resolve())
        return True
    except (ValueError, OSError):
        return False


def run(worktrees: Path, dry_run: bool) -> list[str]:
    msgs: list[str] = []
    if home_is_leaked(HOME, worktrees):
        msgs.append(f"WARN: process HOME={HOME} is inside {worktrees} — "
                    "cron children will resolve ~ to a fake home")
    for hermes in find_fake_homes(worktrees):
        if dry_run:
            msgs.append(f"would purge {hermes}")
        else:
            try:
                shutil.rmtree(hermes)
                msgs.append(f"purged leaked fake HOME {hermes}")
            except OSError as exc:
                msgs.append(f"FAILED to purge {hermes}: {exc}")
    return msgs


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--worktrees", default=str(HOME / "worktrees"))
    args = ap.parse_args(argv)
    msgs = run(Path(args.worktrees), args.dry_run)
    for m in msgs:
        print(m)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
