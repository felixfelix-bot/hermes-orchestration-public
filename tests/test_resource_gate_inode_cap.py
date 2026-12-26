#!/usr/bin/env python3
"""Regression: resource_gate must hold dispatch on inode exhaustion.

2026-10-06 node-g hit 100% inodes with disk at 69%; the disk/mem/load caps alone
did not catch it.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
RG = Path(os.environ.get("RG_PATH", HERE.parent / "scripts" / "fleet" / "resource_gate.py"))


def _load():
    spec = importlib.util.spec_from_file_location("resource_gate_under_test", RG)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _beat(**kw):
    b = {
        "node": "n",
        "ts": 10**9,
        "load1": 0.1,
        "load1_per_cpu": 0.1,
        "mem_available_mb": 4000,
        "disk_free_gb": 50,
        "hermes_workers": 0,
        "inode_used_pct": 10.0,
    }
    b.update(kw)
    return b


def _caps(mod):
    c = dict(mod.DEFAULT_CAPS)
    c["stale_after_s"] = 10**9
    return c


def test_inode_exhaustion_blocks_dispatch():
    mod = _load()
    ev = mod.evaluate(_beat(inode_used_pct=99.0), _caps(mod), 10**9 + 1)
    assert ev["dispatchable"] is False
    assert any("inodes" in r for r in ev["reasons"]), ev["reasons"]


def test_healthy_node_is_dispatchable():
    mod = _load()
    ev = mod.evaluate(_beat(), _caps(mod), 10**9 + 1)
    assert ev["dispatchable"] is True
    assert ev["inode_used_pct"] == 10.0


def test_missing_inode_field_does_not_block():
    mod = _load()
    beat = _beat()
    del beat["inode_used_pct"]
    ev = mod.evaluate(beat, _caps(mod), 10**9 + 1)
    assert ev["dispatchable"] is True
