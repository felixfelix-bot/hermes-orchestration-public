#!/usr/bin/env python3
"""Tests for the disk term in fleet_health.headroom_score (Phase V6.5)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "fh", ROOT / "scripts" / "fleet" / "fleet_health.py")
fh = importlib.util.module_from_spec(spec)
sys.modules["fh"] = fh
spec.loader.exec_module(fh)


def _h(disk_free):
    return {"nproc": 8, "load1_per_cpu": 0.0, "mem_total_mb": 16000,
            "mem_available_mb": 14000, "hermes_workers": 0, "fleet_cap": 4,
            "disk_free_gb": disk_free}


def test_low_disk_lowers_headroom():
    assert fh.headroom_score(_h(128)) == 1.0
    assert fh.headroom_score(_h(43)) < 0.5      # node-a: (43-10)/90 ~ 0.37
    assert fh.headroom_score(_h(5)) == 0.0      # below floor
