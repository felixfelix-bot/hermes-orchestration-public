#!/usr/bin/env python3
"""Tests for scripts/fleet/apply_node_caps.py (Phase W2.6)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "anc", ROOT / "scripts" / "fleet" / "apply_node_caps.py")
anc = importlib.util.module_from_spec(spec)
sys.modules["anc"] = anc
spec.loader.exec_module(anc)


def test_apply_is_idempotent_and_preserves_other_caps(tmp_path):
    f = tmp_path / "fleet.json"
    f.write_text(json.dumps({"node": "vps1", "caps": {"min_disk_free_gb": 15}}))
    assert anc.apply_caps(f, "vps1", 1, 1) is True
    d = json.loads(f.read_text())
    assert d["caps"]["static_cap"] == 1 and d["caps"]["max_workers"]["vps1"] == 1
    assert d["caps"]["min_disk_free_gb"] == 15
    assert anc.apply_caps(f, "vps1", 1, 1) is False
