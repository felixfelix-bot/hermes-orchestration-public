#!/usr/bin/env python3
"""Two copies of repo_consolidate.py exist in this repo; they must not diverge.

The cron runs `~/.hermes/scripts/repo-consolidate.sh`, which resolves
`$SCRIPT_DIR/repo_consolidate.py` -- the LIVE file, mirrored from
`state/manager/scripts/repo_consolidate.py`. A second copy lives at
`scripts/fleet/repo_consolidate.py` and had silently gone stale: it was 481
lines against the authority's 558 and contained no `reopen_suppressed`,
no `should_open_pr` and no `counted_repos`.

That divergence is how the closed-PR guard was lost. Whichever copy a wrapper
happened to resolve, one of them re-opened every deliberately closed PR. A
guard that exists in one of two copies is not a guard.

This test fails if the two copies differ, so a fix can never land in one and
be silently absent from the other.
"""
import hashlib
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
AUTHORITY = os.path.join(ROOT, "state", "manager", "scripts", "repo_consolidate.py")
MIRROR = os.path.join(ROOT, "scripts", "fleet", "repo_consolidate.py")

# The third copy is the one state-sync writes FROM: `state_sync.py` mirrors
# ~/.hermes/profiles/manager/scripts/*.py -> state/manager/scripts. So the
# profile copy decides what master ends up holding at the next sync. If it
# lags, a merged fix is overwritten by an older file -- which is how the
# closed-PR guard was lost twice. It is checked here only when present, so the
# test stays runnable in a bare repo checkout (CI, a fresh clone).
PROFILE_SYNC_SOURCE = os.path.expanduser(
    "~/.hermes/profiles/manager/scripts/repo_consolidate.py")

# The behaviours that must be present in the copy the cron actually executes.
REQUIRED = ("reopen_suppressed", "def should_open_pr", "counted_repos", 'review/*')


def test_both_copies_exist():
    assert os.path.isfile(AUTHORITY), f"missing authority copy: {AUTHORITY}"
    assert os.path.isfile(MIRROR), f"missing mirror copy: {MIRROR}"


def test_copies_are_byte_identical():
    """A guard in one copy and not the other is not a guard."""
    a = open(AUTHORITY, "rb").read()
    b = open(MIRROR, "rb").read()
    ha, hb = hashlib.sha256(a).hexdigest(), hashlib.sha256(b).hexdigest()
    assert ha == hb, (
        "repo_consolidate.py has diverged between the two copies:\n"
        f"  {AUTHORITY}\n    sha={ha[:12]} size={len(a)}\n"
        f"  {MIRROR}\n    sha={hb[:12]} size={len(b)}\n"
        "Whichever copy a wrapper resolves, the other one is wrong. Keep them identical.")


def test_profile_copy_matches_or_is_absent():
    """The profile copy is state-sync's source of truth; if it lags, it reverts master."""
    if not os.path.isfile(PROFILE_SYNC_SOURCE):
        return  # bare checkout: nothing to compare, and absence is not a failure
    a = open(AUTHORITY, "rb").read()
    b = open(PROFILE_SYNC_SOURCE, "rb").read()
    ha, hb = hashlib.sha256(a).hexdigest(), hashlib.sha256(b).hexdigest()
    assert ha == hb, (
        "the state-sync SOURCE copy lags the repo copy:\n"
        f"  repo    {AUTHORITY}\n    sha={ha[:12]} size={len(a)}\n"
        f"  profile {PROFILE_SYNC_SOURCE}\n    sha={hb[:12]} size={len(b)}\n"
        "state_sync.py copies profile -> state/manager/scripts, so this file "
        "will overwrite the merged version at the next sync and silently revert it.")


def test_both_copies_carry_the_closed_pr_guard():
    """Belt and braces: byte equality is necessary but this names WHAT matters."""
    for path in (AUTHORITY, MIRROR):
        src = open(path).read()
        for marker in REQUIRED:
            assert marker in src, (
                f"{path} is missing {marker!r}. Without reopen_suppressed the "
                "consolidation job re-opens PRs that were deliberately closed at "
                "the same head sha.")
