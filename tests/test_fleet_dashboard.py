#!/usr/bin/env python3
"""Tests for scripts/fleet/build_fleet_dashboard.py (Phase S P6.2)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"

spec = importlib.util.spec_from_file_location("build_fleet_dashboard", FLEET / "build_fleet_dashboard.py")
bld = importlib.util.module_from_spec(spec)
sys.modules["build_fleet_dashboard"] = bld
spec.loader.exec_module(bld)


def _write(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj))


def test_collect_merges_self_and_peers(tmp_path):
    _write(tmp_path / "fleet_health.json", {"node": "node-a", "load1_per_cpu": 0.5})
    _write(tmp_path / "peers" / "node-e.health.json", {"node": "node-e", "load1_per_cpu": 0.1})
    nodes = {n["node"] for n in bld.collect(tmp_path)}
    assert nodes == {"node-a", "node-e"}


def test_render_contains_nodes_and_component_badges(tmp_path):
    nodes = [
        {"node": "node-e", "role": "worker", "load1_per_cpu": 0.2, "mem_total_mb": 8000,
         "mem_available_mb": 4000, "disk_free_gb": 40, "hermes_workers": 1, "fleet_cap": 2,
         "units_1h": 3,
         "components": {"gateway": {"status": "ok"}, "kanban_sync": {"status": "degraded"}}},
    ]
    out = bld.render(nodes, {"node-e": 7})
    assert "node-e" in out
    assert "badge ok" in out and "badge warn" in out
    assert ">7<" in out  # throughput cell


def test_throughput_groups_by_claimer_host(tmp_path):
    board = tmp_path / "b1"
    board.mkdir()
    import sqlite3
    c = sqlite3.connect(board / "kanban.db")
    c.execute("CREATE TABLE task_runs (metadata TEXT, status TEXT, ended_at REAL)")
    c.executemany("INSERT INTO task_runs VALUES (?,?,?)", [
        (json.dumps({"claimer": "node-e:123"}), "completed", 0),
        (json.dumps({"claimer": "node-e:456"}), "completed", 0),
        (json.dumps({"claimer": "node-f:9"}), "crashed", 0),
    ])
    c.commit()
    c.close()
    assert bld.throughput(tmp_path, host_map={}) == {"node-e": 2}


def test_throughput_maps_hostname_to_node(tmp_path):
    board = tmp_path / "b1"
    board.mkdir()
    import sqlite3
    c = sqlite3.connect(board / "kanban.db")
    c.execute("CREATE TABLE task_runs (metadata TEXT, status TEXT, ended_at REAL)")
    c.executemany("INSERT INTO task_runs VALUES (?,?,?)", [
        (json.dumps({"claimer": "fleet-DQ05proplus:7"}), "completed", 0),
    ])
    c.commit()
    c.close()
    # hostname normalises to the fleet node id via the map
    assert bld.throughput(tmp_path, host_map={"fleet-node-b": "node-b"}) == {"node-b": 1}
