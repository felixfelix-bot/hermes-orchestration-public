#!/usr/bin/env python3
"""WS2B: failover override precedence for fleet_root.load_pin."""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "fleet_root", ROOT / "scripts" / "fleet" / "fleet_root.py")
fr = importlib.util.module_from_spec(SPEC)
sys.modules["fleet_root"] = fr
SPEC.loader.exec_module(fr)


def _bot(tmp_path: Path):
    (tmp_path / "router.json").write_text(json.dumps({"active": "node-a"}))
    return tmp_path


def test_fresh_override_beats_router_json(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    (bot / "router_leader.json").write_text(json.dumps(
        {"leader": "node-f", "ts": time.time(), "epoch": 2}))
    monkeypatch.setattr(fr, "BOT", bot)
    assert fr.load_pin() == "node-f"


def test_stale_override_falls_back_to_pin(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    (bot / "router_leader.json").write_text(json.dumps(
        {"leader": "node-f", "ts": 1.0, "epoch": 2}))
    monkeypatch.setattr(fr, "BOT", bot)
    assert fr.load_pin() == "node-a"


def test_env_pin_wins(tmp_path, monkeypatch):
    bot = _bot(tmp_path)
    (bot / "router_leader.json").write_text(json.dumps(
        {"leader": "node-f", "ts": time.time(), "epoch": 2}))
    monkeypatch.setattr(fr, "BOT", bot)
    monkeypatch.setenv("FLEET_ROOT_PIN", "node-e")
    assert fr.load_pin() == "node-e"
