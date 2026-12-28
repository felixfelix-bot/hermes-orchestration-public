"""Tests for the single-machine / failover readiness report."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/fleet_readiness.py"
spec = importlib.util.spec_from_file_location("fleet_readiness", SCRIPT)
fr = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(fr)


def test_real_placement_report_structure():
    report = fr.analyze(fr.load(None))
    assert report["anchor"] == "node-f"
    assert report["single_node_capable"] == []
    assert report["all_singletons_covered_by_minimum_set"] is True
    assert report["minimum_node_count"] >= 1
    for name, spec in report["singletons"].items():
        assert spec["active"] in spec["candidates"], name


def test_synthetic_single_node_capable():
    placement = {
        "anchor": {"active": "a", "keep_always_on": ["a"]},
        "node_capabilities": {"a": ["cap:fleet-node", "cap:x"]},
        "singletons": {"svc": {"active": "a", "candidates": ["a"],
                               "required_capabilities": ["cap:x"]}},
    }
    report = fr.analyze(placement)
    assert report["single_node_capable"] == ["a"]
    assert report["minimum_node_set"] == ["a"]
    assert report["one_node_gaps_for_top"] == {}


def test_cli_json_and_text():
    proc = subprocess.run([sys.executable, str(SCRIPT), "--json"], text=True, capture_output=True)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["anchor"] == "node-f"
    text = subprocess.run([sys.executable, str(SCRIPT)], text=True, capture_output=True)
    assert text.returncode == 0
    assert "anchor=node-f" in text.stdout
    assert "minimum_node_set" in text.stdout
