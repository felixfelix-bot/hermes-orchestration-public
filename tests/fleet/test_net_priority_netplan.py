"""Tests for net_priority_netplan render (2026-10-13)."""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import yaml

SPEC = pathlib.Path(__file__).resolve().parents[2] / "scripts/fleet/net_priority_netplan.py"
_s = importlib.util.spec_from_file_location("npp", SPEC)
npp = importlib.util.module_from_spec(_s)
sys.modules["npp"] = npp
_s.loader.exec_module(npp)

CFG = {"wired_metric": 100,
       "ethernet_allowlist_macs": ["00:e0:4c:36:04:3e"],
       "secondary_macs": ["6c:6e:07:50:cd:79"]}


def test_render_primary_default_and_secondary_noroute():
    doc = yaml.safe_load(npp.render(CFG))
    eth = doc["network"]["ethernets"]
    prim = eth["uplink-primary-0"]
    sec = eth["uplink-secondary-0"]
    assert prim["match"]["macaddress"] == "00:e0:4c:36:04:3e"
    assert prim["dhcp4-overrides"]["route-metric"] == 100
    assert "use-routes" not in prim["dhcp4-overrides"]
    assert sec["match"]["macaddress"] == "6c:6e:07:50:cd:79"
    assert sec["dhcp4-overrides"]["use-routes"] is False
    assert "route-metric" not in sec["dhcp4-overrides"]


def test_render_is_valid_yaml_and_empty_ok():
    assert yaml.safe_load(npp.render({}))["network"]["ethernets"] in (None, {})
