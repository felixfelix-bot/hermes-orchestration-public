#!/usr/bin/env python3
"""Contract tests for roles/13-fleet-node-base — LAN-first mDNS (2026-10-12).

Nodes on the same LAN switch (node-a + node-f) must resolve each other's
`<host>.local` names WITHOUT hair-pinning through the .fips mesh (metered WAN)
or a VPS jump. The role installs avahi + libnss-mdns and wires nsswitch.

Run: python3 -m pytest tests/test_role13_lan_mdns.py -q
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "13-fleet-node-base"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())


def test_mdns_enabled_by_default():
    assert DEFAULTS.get("fleet_mdns_enabled") is True


def test_installs_avahi_and_libnss_mdns():
    assert "avahi-daemon" in TASKS
    assert "libnss-mdns" in TASKS


def test_wires_nsswitch_mdns4_minimal():
    assert "mdns4_minimal [NOTFOUND=return]" in TASKS
    assert "/etc/nsswitch.conf" in TASKS


def test_avahi_service_managed():
    assert "name: avahi-daemon" in TASKS
    assert "enabled: true" in TASKS


def test_lan_first_framing_documented():
    # the rationale (avoid the metered WAN) must be stated so the intent survives
    assert "metered WAN" in TASKS or "LAN-first" in TASKS
