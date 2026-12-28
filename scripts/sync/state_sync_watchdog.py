#!/usr/bin/env python3
"""state-sync-watchdog.py — belt-and-braces guard for state_sync publication.

The state-sync cron (systemd timer, daily 03:00) publishes live Hermes state
into the hermes-orchestration repo. The core fix (state_sync.py::_publish)
now fetches + reconciles before pushing and raises loudly on failure, but this
watchdog is the independent backstop: it alerts when local commits have been
sitting unpushed for too long, or when no sync commit has landed recently.

Silent on success (empty stdout). On any trip, emits ONE aggregated alert
block. Follows the unified-system-alert.sh / --no-agent convention:

    empty stdout = silent, non-empty stdout = delivered verbatim.

Checks (thresholds env-overridable):

  1. Unpublished commits: local master is ahead of origin/master
     (origin/master..HEAD non-empty) for more than UNPUBLISHED_MAX_AGE_SECONDS.
     This is the exact failure mode the task fixed: state_sync "succeeded"
     while nothing was published and the two lines drifted apart for weeks.
  2. Stale sync: no commit with the state-sync: prefix has landed in the repo
     for more than STALE_MAX_AGE_SECONDS. (Only fires when there are pending
     changes in the working tree, so a legitimately-quiet repo with nothing to
     commit does not trip it.)

The script is stdlib-only and runs under plain python3 (cron/ansible safe).
"""
from __future__ import annotations

import argparse
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# thresholds (seconds)
UNPUBLISHED_MAX_AGE_SECONDS = 6 * 3600   # 6h of unpushed local commits -> alert
STALE_MAX_AGE_SECONDS = 26 * 3600        # > 26h since last sync commit (daily job)

SYNC_COMMIT_PREFIX = "state-sync:"


# --------------------------------------------------------------------------- #
# pure evaluation helpers (explicit inputs => unit-testable)
# --------------------------------------------------------------------------- #
def unpublished_alert(local_ahead: int, age_seconds: float) -> str | None:
    """Alert if local master is ahead of origin/master and has been for too long."""
    if local_ahead <= 0:
        return None
    if age_seconds < UNPUBLISHED_MAX_AGE_SECONDS:
        return None
    return (
        f"state-sync: {local_ahead} commit(s) unpushed for "
        f"{age_seconds / 3600:.1f}h (> {UNPUBLISHED_MAX_AGE_SECONDS / 3600:.0f}h) "
        f"— origin/master is behind local master"
    )


def stale_alert(last_sync_age_seconds: float, has_pending_changes: bool) -> str | None:
    """Alert if no state-sync commit landed recently AND there are pending changes."""
    if not has_pending_changes:
        return None
    if last_sync_age_seconds is None or last_sync_age_seconds < STALE_MAX_AGE_SECONDS:
        return None
    return (
        f"state-sync: no sync commit for {last_sync_age_seconds / 3600:.1f}h "
        f"(> {STALE_MAX_AGE_SECONDS / 3600:.0f}h) with pending changes in the tree"
    )


# --------------------------------------------------------------------------- #
# gatherers (real I/O)
# --------------------------------------------------------------------------- #
def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def local_ahead_count(repo: Path) -> int:
    """Number of commits local master is ahead of origin/master (0 if none)."""
    try:
        out = _git(repo, "rev-list", "--count", "origin/master..HEAD")
        return int(out)
    except (RuntimeError, ValueError):
        return 0


def last_sync_commit_age(repo: Path) -> float | None:
    """Age in seconds of the most recent state-sync: commit, or None if none."""
    try:
        ts = _git(
            repo, "log", "-1", "--format=%ct",
            f"--grep=^{SYNC_COMMIT_PREFIX}")
        if not ts:
            return None
        return time.time() - float(ts)
    except (RuntimeError, ValueError):
        return None


def has_pending_changes(repo: Path) -> bool:
    """True if the working tree has any changes (tracked or untracked)."""
    try:
        out = _git(repo, "status", "--porcelain")
        return bool(out.strip())
    except RuntimeError:
        return False


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="State-sync publication watchdog")
    ap.add_argument("--repo", type=str,
                    default=str(Path.home() / "hermes-orchestration"))
    args = ap.parse_args(argv)

    repo = Path(args.repo).expanduser()
    if not (repo / ".git").exists():
        print(f"state-sync-watchdog: {repo} is not a git repo — skipping", file=sys.stderr)
        return 0

    alerts: list[str] = []

    # 1. Unpublished commits (the core failure mode).
    ahead = local_ahead_count(repo)
    if ahead > 0:
        # How long has the oldest unpushed commit been sitting? Use the age of
        # the newest local-only commit as a lower bound on the drift window.
        try:
            oldest_unpushed_ts = float(_git(
                repo, "log", "-1", "--format=%ct", "origin/master..HEAD"))
            age = time.time() - oldest_unpushed_ts
        except (RuntimeError, ValueError):
            age = 0.0
        alert = unpublished_alert(ahead, age)
        if alert:
            alerts.append(alert)

    # 2. Stale sync with pending changes.
    last_age = last_sync_commit_age(repo)
    alert = stale_alert(last_age, has_pending_changes(repo))
    if alert:
        alerts.append(alert)

    if alerts:
        print("🚨 STATE-SYNC WATCHDOG")
        for a in alerts:
            print(f"   • {a}")
    return 0  # watchdog never exits nonzero on a trip — the message IS the signal


if __name__ == "__main__":
    sys.exit(main())
