#!/usr/bin/env python3
"""Regression: quarantine must not crash on a dangling symlink.

2026-10-07: ``~/.hermes/quarantine`` is a symlink to an sshfs offload mount.
When that mount was down the symlink dangled and ``mkdir(exist_ok=True)`` raised
``FileExistsError``, crashing the deploy's runtime gate. It must fall back.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
MOD = HERE.parent / "scripts" / "fleet" / "repo_drift_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("repo_drift_check_under_test", MOD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_dangling_symlink_falls_back(tmp_path):
    mod = _load()
    target = tmp_path / "mnt" / "missing" / "quarantine"
    link = tmp_path / "quarantine"
    link.symlink_to(target)
    assert link.is_symlink() and not link.exists()

    got = mod._resolve_quarantine_dir(str(link))
    assert got.exists() and got.is_dir()
    assert got.name == "quarantine-local"


def test_normal_dir_is_used(tmp_path):
    mod = _load()
    d = tmp_path / "q"
    got = mod._resolve_quarantine_dir(str(d))
    assert got == d and got.is_dir()


def test_existing_symlink_to_dir_is_used(tmp_path):
    mod = _load()
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "quarantine"
    link.symlink_to(real)
    got = mod._resolve_quarantine_dir(str(link))
    assert got == link and got.is_dir()
