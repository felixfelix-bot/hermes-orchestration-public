#!/usr/bin/env python3
"""Keep the router-peer opencode default aligned with the fleet default.

The peer template (role 89) is rendered on egress-only hosts such as T14; the
manager/fleet opencode nodes get `state/opencode/opencode.json` via role 52.
Both must offer the same default model, otherwise a peer silently falls back to
an older tier.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "roles" / "89-router-peer-client" / "templates" / "opencode.json.j2"
STATE = ROOT / "state" / "opencode" / "opencode.json"
EXPECTED = "zaiproxy/tier/fleet-3"


def _load_template() -> dict:
    raw = TEMPLATE.read_text()
    # The only Jinja in this file is the secret-file path inside a JSON string.
    return json.loads(re.sub(r"\{\{.*?\}\}", "placeholder", raw, flags=re.S))


def test_peer_default_is_fleet_medium():
    cfg = _load_template()
    assert cfg["model"] == EXPECTED
    assert cfg["small_model"] == "zaiproxy/tier/fleet-1"
    models = cfg["provider"]["zaiproxy"]["models"]
    assert "tier/auto" in models
    assert models["tier/auto"]["name"] == "Fleet auto — Kev triage (live)"
    assert models["tier/auto"]["limit"]["context"] >= 262144
    # manager-min stays selectable and remains the kill-switch/fallback tier
    assert "tier/manager-min" in models
    assert models["tier/manager-min"]["limit"]["context"] >= 262144


def test_peer_and_fleet_defaults_do_not_drift():
    assert _load_template()["model"] == json.loads(STATE.read_text())["model"]
