#!/usr/bin/env python3
"""P3 (2026-10-09) — storage-health signal feeds the offload/placement equation.

A wedged network mount under $HOME (the node-b sshfs) or an unwritable HERMES must
make a node un-attractive: headroom_score -> 0 and the dispatch gate blocks it.
Reads /proc only (no I/O into a path), so the probe itself cannot hang.

Run: python3 -m pytest tests/test_storage_health.py -q
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENG = HERE.parent / "scripts" / "fleet"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ENG / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fh = _load("fleet_health")
rg = _load("resource_gate")


def test_storage_health_shape():
    s = fh._storage_health()
    assert isinstance(s["storage_ok"], bool)
    assert isinstance(s["d_state_count"], int)
    assert isinstance(s["network_mounts"], list)


def _health(storage_ok):
    return {"nproc": 4, "load1_per_cpu": 0.0, "mem_total_mb": 8000,
            "mem_available_mb": 7000, "hermes_workers": 0, "fleet_cap": 4,
            "disk_free_gb": 100, "storage_ok": storage_ok}


def test_headroom_zero_when_storage_not_ok():
    assert fh.headroom_score(_health(False)) == 0.0


def test_headroom_positive_when_storage_ok():
    assert fh.headroom_score(_health(True)) > 0.0


def _caps():
    return {"stale_after_s": 120, "max_load_per_cpu": 0.8,
            "min_mem_available_mb": 100, "min_disk_free_gb": 1,
            "max_inode_used_pct": 95, "max_workers": {}}


def test_resource_gate_blocks_storage_not_ok():
    beat = {"node": "n1", "ts": int(time.time()), "load1_per_cpu": 0.1,
            "mem_available_mb": 5000, "disk_free_gb": 50, "inode_used_pct": 10,
            "hermes_workers": 0, "storage_ok": False}
    ev = rg.evaluate(beat, _caps(), int(time.time()))
    assert ev["dispatchable"] is False
    assert any("storage" in r for r in ev["reasons"])


def test_resource_gate_allows_storage_ok():
    beat = {"node": "n1", "ts": int(time.time()), "load1_per_cpu": 0.1,
            "mem_available_mb": 5000, "disk_free_gb": 50, "inode_used_pct": 10,
            "hermes_workers": 0, "storage_ok": True}
    ev = rg.evaluate(beat, _caps(), int(time.time()))
    assert ev["dispatchable"] is True
