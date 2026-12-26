#!/usr/bin/env python3
"""Tests for Phase P guards: run_gate.sh, mount_health_guard, symlink_scan."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLEET = ROOT / "scripts" / "fleet"
CI = ROOT / "scripts" / "ci"
for p in (str(FLEET),):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load(name):
    spec = importlib.util.spec_from_file_location(name, FLEET / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m


mh = _load("mount_health_guard")
ss = _load("symlink_scan")


# ── run_gate.sh ─────────────────────────────────────────────────────────────
def _gate(*cmd):
    return subprocess.run(["bash", str(CI / "run_gate.sh"), "t", "--", *cmd],
                          capture_output=True, text=True)


def test_gate_real_rc_green():
    r = _gate("bash", "-c", "echo 'ok  pkg/x'; exit 0")
    assert r.returncode == 0 and "void=0" in r.stdout


def test_gate_real_rc_red():
    r = _gate("bash", "-c", "echo 'FAIL pkg/y'; exit 3")
    assert r.returncode == 3 and "rc=3" in r.stdout


def test_gate_void_is_not_green():
    r = _gate("bash", "-c", "true")           # no output at all
    assert r.returncode == 66 and "VOID" in r.stdout


def test_gate_module_cache_error_is_void():
    r = _gate("bash", "-c", "echo 'open .../pkg/mod/x: no such file or directory'")
    assert r.returncode == 66


# ── run_gate.sh vs pytest's "N passed" summary (false VOID, 2026-09-28) ──────
# The VOID heuristic used to be Go-only (`ok` / `--- PASS` / `FAIL`), so every
# green pytest run was declared VOID and the wrapper exited 66 on a pass.
def test_gate_pytest_passed_summary_is_not_void():
    r = _gate("bash", "-c", "echo '..................  [100%]'; echo '18 passed in 0.13s'; exit 0")
    assert r.returncode == 0, r.stdout
    assert "void=0" in r.stdout


def test_gate_pytest_passed_with_skipped_and_xfailed_is_not_void():
    r = _gate("bash", "-c", "echo '3 passed, 2 skipped, 1 xfailed in 0.10s'; exit 0")
    assert r.returncode == 0 and "void=0" in r.stdout, r.stdout


def test_gate_pytest_verbose_summary_is_not_void():
    """Default (non `-q`) pytest decorates the summary: `==== 18 passed in 0.1s ====`."""
    r = _gate("bash", "-c", "echo '=== 18 passed in 0.13s ==='; exit 0")
    assert r.returncode == 0 and "void=0" in r.stdout, r.stdout


def test_gate_pytest_failed_summary_is_red_not_void():
    """A real pytest summary is a signal — including a FAILING one: rc must survive."""
    r = _gate("bash", "-c", "echo '2 failed, 16 passed in 0.20s'; exit 1")
    assert r.returncode == 1, r.stdout
    assert "void=0" in r.stdout


def test_gate_pytest_error_summary_is_not_void():
    r = _gate("bash", "-c", "echo '1 error in 0.10s'; exit 1")
    assert r.returncode == 1 and "void=0" in r.stdout, r.stdout


def test_gate_pytest_no_tests_ran_is_still_void():
    """Failing closed is preserved: a suite that collected nothing is NOT a signal."""
    r = _gate("bash", "-c", "echo 'no tests ran in 0.01s'; exit 5")
    assert r.returncode == 66 and "VOID" in r.stdout, r.stdout


def test_gate_module_cache_error_beats_pytest_signal():
    """The module-cache signature still fails closed even alongside a summary line."""
    r = _gate("bash", "-c",
              "echo 'could not create module cache: permission denied'; "
              "echo '18 passed in 0.13s'; exit 0")
    assert r.returncode == 66, r.stdout


def test_gate_arbitrary_prose_without_signal_is_still_void():
    r = _gate("bash", "-c", "echo 'build finished, nothing interesting here'")
    assert r.returncode == 66, r.stdout


# ── mount_health_guard ──────────────────────────────────────────────────────
def test_unmounted_is_not_a_stall(tmp_path):
    # `check` only flags a *mounted-but-hung* mount; unmounted is handled by
    # --heal (2026-09-27: offload is no longer purely cold-archival).
    stalled, why = mh.check(str(tmp_path))
    assert not stalled and "not mounted" in why


def test_heal_reports_already_mounted():
    # "/" is always a mount; heal must be a no-op.
    did, why = mh.heal("/")
    assert did is False and "already mounted" in why


def test_heal_attempts_remount_when_unmounted(tmp_path, monkeypatch):
    calls = []

    class R:
        returncode = 0

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return R()

    monkeypatch.setattr(mh.subprocess, "run", fake_run)
    # Force the post-attempt mount check to succeed after the first try.
    real = mh.os.path.ismount
    state = {"n": 0}

    def fake_ismount(p):
        state["n"] += 1
        return state["n"] > 1

    monkeypatch.setattr(mh.os.path, "ismount", fake_ismount)
    try:
        did, why = mh.heal(str(tmp_path))
    finally:
        monkeypatch.setattr(mh.os.path, "ismount", real)
    assert did is True and "remounted" in why and calls


# ── symlink_scan ────────────────────────────────────────────────────────────
def test_scan_finds_mount_symlink(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    (home / "go").symlink_to("/mnt/node-b-lexar/cw-offload/go")
    (home / "local").mkdir()
    hits = ss.scan(str(home), mount="/mnt/node-b-lexar")
    assert len(hits) == 1 and hits[0]["link"].endswith("/go")


def test_scan_allowlist_advisory(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    link = home / "go"
    link.symlink_to("/mnt/node-b-lexar/cw-offload/go")
    allow = tmp_path / "allow.json"
    allow.write_text('{"known": ["%s"]}' % link)
    known = ss.load_allow(str(allow))
    assert str(link) in known
