#!/usr/bin/env python3
"""Regression: fleet_lkg.snapshot must self-cap (2026-10-06 node-g: 12,383 dirs
because the scheduled prune never ran on that node)."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
LKG = Path(os.environ.get("LKG_PATH", HERE.parent / "scripts" / "fleet" / "fleet_lkg.py"))


def _load():
    spec = importlib.util.spec_from_file_location("fleet_lkg_under_test", LKG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _mk(root, n):
    ids = [f"202601{i:02d}T000000Z" for i in range(n)]
    for i in ids:
        (root / i).mkdir()
    return ids


def test_hard_cap_drops_oldest(tmp_path, monkeypatch):
    mod = _load()
    root = tmp_path / "fleet_lkg"
    root.mkdir()
    _mk(root, 10)
    monkeypatch.setattr(mod, "ROOT", root)
    monkeypatch.setattr(mod, "INDEX", root / "index.json")
    removed = mod._enforce_hard_cap(5)
    assert removed == 5
    assert len([q for q in root.iterdir() if q.is_dir()]) == 5


def test_hard_cap_preserves_good(tmp_path, monkeypatch):
    mod = _load()
    root = tmp_path / "fleet_lkg"
    root.mkdir()
    ids = _mk(root, 10)
    monkeypatch.setattr(mod, "ROOT", root)
    monkeypatch.setattr(mod, "INDEX", root / "index.json")
    mod._save_index({"snapshots": [{"id": ids[0], "status": "good", "ts": 0}]})
    mod._enforce_hard_cap(5)
    # The protected 'good' snapshot (oldest) must survive.
    assert (root / ids[0]).is_dir()
    assert len([q for q in root.iterdir() if q.is_dir()]) == 5


def test_noop_when_under_cap(tmp_path, monkeypatch):
    mod = _load()
    root = tmp_path / "fleet_lkg"
    root.mkdir()
    _mk(root, 3)
    monkeypatch.setattr(mod, "ROOT", root)
    monkeypatch.setattr(mod, "INDEX", root / "index.json")
    assert mod._enforce_hard_cap(5) == 0
