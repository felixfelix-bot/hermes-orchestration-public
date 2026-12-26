#!/usr/bin/env python3
"""Tests for session_reset_guard.py (no-automatic-context-reset guard).

Pins the invariant that the guard (a) flags any EXPLICIT non-`none`
`session_reset.mode`, (b) leaves a config that already says `none` alone,
(c) ignores a `mode:` key that lives outside the `session_reset:` block, and
(d) adds the block (mode `none`) when it is missing so live matches the D-176
desired state. Writes are atomic and backed up.

Run: python3 -m pytest scripts/fleet/test_session_reset_guard.py -v
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("session_reset_guard_mod",
                                               HERE / "session_reset_guard.py")
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def _mkhome(tmp_path: Path, name: str, text: str) -> Path:
    d = tmp_path / "profiles" / name
    d.mkdir(parents=True, exist_ok=True)
    f = d / "config.yaml"
    f.write_text(text)
    return f


def test_flags_explicit_non_none_mode(tmp_path):
    f = _mkhome(tmp_path, "a", "session_reset:\n  mode: both\n  at_hour: 4\n")
    assert guard.inspect(f)["state"] == "reset"


def test_none_is_ok(tmp_path):
    f = _mkhome(tmp_path, "a", "session_reset:\n  mode: none\n")
    assert guard.inspect(f)["state"] == "none"


def test_missing_block_is_not_a_violation(tmp_path):
    f = _mkhome(tmp_path, "a", "model:\n  default: x\n")
    assert guard.inspect(f)["state"] == "missing"


def test_ignores_mode_outside_session_reset_block(tmp_path):
    f = _mkhome(tmp_path, "a", "model:\n  mode: both\nsession_reset:\n  mode: none\n")
    assert guard.inspect(f)["state"] == "none"


def test_apply_sets_none_only_in_block_preserving_rest(tmp_path):
    f = _mkhome(
        tmp_path, "a",
        "model:\n  mode: both\nsession_reset:\n  mode: both  # note\n  at_hour: 4\nother:\n  mode: daily\n",
    )
    assert guard.apply_one(f, dry_run=False) is True
    out = f.read_text()
    assert "session_reset:\n  mode: none  # note\n" in out
    assert "model:\n  mode: both\n" in out          # untouched
    assert "other:\n  mode: daily\n" in out        # untouched
    assert guard.inspect(f)["state"] == "none"
    # idempotent
    assert guard.apply_one(f, dry_run=False) is False


def test_apply_adds_missing_block(tmp_path):
    f = _mkhome(tmp_path, "a", "model:\n  default: x\n")
    assert guard.apply_one(f, dry_run=False) is True
    out = f.read_text()
    assert "session_reset:\n  mode: none\n  at_hour: 4\n  idle_minutes: 1440\n" in out
    assert guard.inspect(f)["state"] == "none"


def test_dry_run_writes_nothing(tmp_path):
    f = _mkhome(tmp_path, "a", "session_reset:\n  mode: both\n")
    before = f.read_text()
    assert guard.apply_one(f, dry_run=True) is True
    assert f.read_text() == before
    assert not list(f.parent.glob("*.bak-*"))
