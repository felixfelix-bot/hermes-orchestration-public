#!/usr/bin/env python3
"""Regression test: `configctl apply` must CREATE a missing live file.

This is the "drop a unit in config/desired/ and it becomes live" contract that
the systemd surface (authority=repo, mode=exact) depends on.

Bug (found 2026-10-10, live read-back): `op_apply` reported

    [apply] systemd.user:codex-quota-bridge.timer:missing_live None <- desired

at rc=0 and appended a ledger entry, but wrote NOTHING. `_file_diffs` returns
`kind="missing_live"` precisely when the live file does not exist, and
`_apply_file` filtered the actionable diffs down to

    ("content", "key", "missing_key")

which excludes "missing_live" -- so a brand-new managed file could never be
created, and the false success (printed line + ledger row) hid it.

The test runs the real CLI with CONFIGCTL_HOME pointed at a scratch home, so it
touches no live config, and asserts the file actually lands.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIGCTL = ROOT / "scripts" / "governance" / "configctl.py"

# A target whose live path is a new file we can safely assert on. Kept to the
# systemd.user tree: it is repo-authority + mode=exact, i.e. exactly the surface
# that must materialise a unit that does not exist yet.
TARGET = "systemd.user"
UNIT = "codex-quota-bridge.timer"


def _python_with_ruamel() -> str:
    """configctl needs ruamel.yaml; not every interpreter on this host has it."""
    for cand in (sys.executable, "/usr/bin/python3", "python3"):
        try:
            p = subprocess.run([cand, "-c", "import ruamel.yaml"],
                               capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            continue
        if p.returncode == 0:
            return cand
    raise AssertionError("no interpreter with ruamel.yaml available")


def _apply(scratch: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["CONFIGCTL_HOME"] = str(scratch)
    return subprocess.run(
        [_python_with_ruamel(), str(CONFIGCTL), "apply", "--files-only",
         "--target", TARGET],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=300,
    )


def test_apply_creates_a_missing_live_file(tmp_path):
    """RED before the fix: apply reports the diff but writes no file."""
    scratch = tmp_path / "home"
    scratch.mkdir()
    live = scratch / ".config" / "systemd" / "user" / UNIT
    assert not live.exists(), "precondition: live file must not exist yet"

    r = _apply(scratch)
    assert r.returncode == 0, f"apply failed rc={r.returncode}\n{r.stdout}\n{r.stderr}"

    assert live.exists(), (
        "apply reported the missing_live diff but did not create the file. "
        f"stdout:\n{r.stdout}\nstderr:\n{r.stderr}"
    )

    # Content must be the desired state, not an empty placeholder.
    desired = ROOT / "config" / "desired" / "systemd" / UNIT
    assert live.read_text() == desired.read_text()


def test_apply_is_idempotent_after_creating_the_file(tmp_path):
    """A second run must be a no-op -- 'no changes' and rc=0."""
    scratch = tmp_path / "home"
    scratch.mkdir()

    first = _apply(scratch)
    assert first.returncode == 0, first.stderr
    assert "configctl: no changes" not in first.stdout, (
        "first run should have applied the missing units"
    )

    second = _apply(scratch)
    assert second.returncode == 0, second.stderr
    assert "configctl: no changes" in second.stdout, (
        f"second run was not idempotent. stdout:\n{second.stdout}"
    )


def test_apply_does_not_claim_success_when_nothing_is_written(tmp_path):
    """No false success: an applied line must correspond to a real write.

    Every `[apply] <surface>` line printed by a real run must have produced the
    live file for file targets that report missing_live.
    """
    scratch = tmp_path / "home"
    scratch.mkdir()
    r = _apply(scratch)
    assert r.returncode == 0

    claimed = [ln for ln in r.stdout.splitlines()
               if ln.startswith("[apply]") and "missing_live" in ln]
    for ln in claimed:
        name = ln.split(":", 1)[1].split(":", 1)[0].strip()
        assert (scratch / ".config" / "systemd" / "user" / name).exists(), (
            f"apply claimed {name!r} but the file is absent: {ln}"
        )
