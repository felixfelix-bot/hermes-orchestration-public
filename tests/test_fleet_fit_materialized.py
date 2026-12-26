#!/usr/bin/env python3
"""O3 (2026-10-09) — a node must not advertise repos it cannot work in.

`materialize_private_boards` leaves a HOLLOW .git (no commits / no origin) when
the authenticated clone fails. Counting that in `fleet_fit.json` made the fleet
route work to a peer with an empty tree. `fleet_fit_build._is_materialized` must
require a resolvable HEAD.

Run: python3 -m pytest tests/test_fleet_fit_materialized.py -q
"""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE.parent / "scripts" / "fleet"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ENGINE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ffb = _load("fleet_fit_build")


def _git(args, cwd):
    subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)


def test_is_materialized_true_for_real_repo(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    _git(["init", "-q", "-b", "main"], real)
    (real / "a.txt").write_text("x")
    _git(["add", "-A"], real)
    _git(["-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init"], real)
    assert ffb._is_materialized(real) is True


def test_is_materialized_false_for_hollow_repo(tmp_path):
    hollow = tmp_path / "hollow"
    hollow.mkdir()
    _git(["init", "-q", "-b", "main"], hollow)  # no commit, no origin
    assert ffb._is_materialized(hollow) is False


def test_is_materialized_false_for_non_repo(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert ffb._is_materialized(plain) is False
