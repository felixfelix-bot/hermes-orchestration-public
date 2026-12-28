#!/usr/bin/env python3
"""Tests for the CRED-H6 mechanical store-mode gate (assert_store_modes.py)."""
from __future__ import annotations

import importlib.util
import os
import stat
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


gate = _load("assert_store_modes", FLEET / "assert_store_modes.py")


def _touch(path: Path, mode: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 16)
    path.chmod(mode)
    return path


def test_finds_every_store_shape(tmp_path):
    _touch(tmp_path / "state.db", 0o600)
    _touch(tmp_path / "state.db.snap-1793012534", 0o600)
    _touch(tmp_path / "state.db.snap-1793012534-wal", 0o600)
    _touch(tmp_path / "manager.sqlite3-backup", 0o600)
    _touch(tmp_path / "worker-reviewer-glm.raw", 0o600)
    _touch(tmp_path / "unrelated.txt", 0o600)
    _touch(tmp_path / "notes.db", 0o600)

    found = {p.name for p in gate.find_stores(tmp_path)}
    assert found == {
        "state.db", "state.db.snap-1793012534", "state.db.snap-1793012534-wal",
        "manager.sqlite3-backup", "worker-reviewer-glm.raw",
    }


def test_clean_run_passes(tmp_path):
    _touch(tmp_path / "state.db.snap-1", 0o600)
    _touch(tmp_path / "a.sqlite3-backup", 0o600)
    assert gate.main(["--path", str(tmp_path)]) == 0


def test_world_readable_store_fails_the_run(tmp_path):
    _touch(tmp_path / "state.db.snap-1", 0o600)
    _touch(tmp_path / "a.sqlite3-backup", 0o644)
    assert gate.main(["--path", str(tmp_path)]) == 1


def test_group_readable_store_fails_too(tmp_path):
    """0640 still lets a second account in the group read the transcript."""
    _touch(tmp_path / "state.db", 0o640)
    assert gate.main(["--path", str(tmp_path)]) == 1


def test_since_scopes_the_gate_to_one_runs_output(tmp_path):
    old = _touch(tmp_path / "state.db.snap-old", 0o644)
    past = time.time() - 3600
    os.utime(old, (past, past))
    _touch(tmp_path / "state.db.snap-new", 0o600)
    # The stale 0644 store predates the run, so the run itself passed.
    assert gate.main(["--path", str(tmp_path), "--since", str(time.time() - 60)]) == 0
    # Without the scope the same tree fails: the gate is not silently narrow.
    assert gate.main(["--path", str(tmp_path)]) == 1


def test_json_reports_the_offending_rows(tmp_path):
    _touch(tmp_path / "state.db.snap-1", 0o644)
    paths = gate.find_stores(tmp_path)
    res = gate.check(paths)
    assert res["checked"] == 1
    assert len(res["not_private"]) == 1
    assert res["not_private"][0]["mode"] == "0644"


def test_missing_path_is_a_usage_error_not_a_pass(tmp_path):
    assert gate.main(["--path", str(tmp_path / "nope")]) == 2


def test_single_file_path_is_accepted(tmp_path):
    f = _touch(tmp_path / "state.db.snap-9", 0o600)
    assert gate.main(["--path", str(f)]) == 0


def test_symlink_is_not_counted_as_a_store(tmp_path):
    victim = _touch(tmp_path / "victim.txt", 0o644)
    (tmp_path / "state.db.link").symlink_to(victim)
    found = [p.name for p in gate.find_stores(tmp_path)]
    assert "state.db.link" not in found
    assert stat.S_IMODE(victim.stat().st_mode) == 0o644
