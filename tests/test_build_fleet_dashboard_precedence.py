"""Precedence tests for the fleet dashboard's node merge."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import build_fleet_dashboard as bfd  # noqa: E402


def _write(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data))


def test_self_health_wins_over_peer_and_raw(tmp_path):
    _write(tmp_path / "fleet_health.json",
           {"node": "node-f", "components": {"egress_dns": {"status": "ok"}}})
    _write(tmp_path / "peers" / "node-f.json", {"node": "node-f", "load1": 1})
    _write(tmp_path / "peers" / "node-f.health.json",
           {"node": "node-f", "components": {"egress_dns": {"status": "down"}}})

    nodes = {n["node"]: n for n in bfd.collect(bot=tmp_path)}
    assert nodes["node-f"]["components"]["egress_dns"]["status"] == "ok"


def test_peer_health_wins_over_raw(tmp_path):
    _write(tmp_path / "peers" / "node-g.json", {"node": "node-g", "load1": 2})
    _write(tmp_path / "peers" / "node-g.health.json",
           {"node": "node-g", "components": {"egress_dns": {"status": "ok"}}})

    nodes = {n["node"]: n for n in bfd.collect(bot=tmp_path)}
    assert nodes["node-g"]["components"]["egress_dns"]["status"] == "ok"


def test_health_components_survive_a_later_raw_file(tmp_path):
    _write(tmp_path / "peers" / "node-e.health.json",
           {"node": "node-e", "components": {"omr_auth": {"status": "ok"}}})
    _write(tmp_path / "peers" / "node-e.json", {"node": "node-e", "load1": 3})

    nodes = {n["node"]: n for n in bfd.collect(bot=tmp_path)}
    assert nodes["node-e"]["components"]["omr_auth"]["status"] == "ok"
