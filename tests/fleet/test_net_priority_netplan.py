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
       "secondary_metric": 900,
       "ethernet_allowlist_macs": ["00:e0:4c:36:04:3e"],
       "secondary_macs": ["6c:6e:07:50:c3:3b"]}


def test_render_primary_default_and_secondary_noroute():
    doc = yaml.safe_load(npp.render(CFG))
    eth = doc["network"]["ethernets"]
    prim = eth["uplink-primary-0"]
    sec = eth["uplink-secondary-0"]
    assert prim["match"]["macaddress"] == "00:e0:4c:36:04:3e"
    assert prim["dhcp4-overrides"]["route-metric"] == 100
    assert "use-routes" not in prim["dhcp4-overrides"]
    assert sec["match"]["macaddress"] == "6c:6e:07:50:c3:3b"
    assert sec["dhcp4-overrides"]["use-routes"] is False
    # 2026-11-03: a secondary NIC on a duplicate subnet must not outrank Wi-Fi.
    assert sec["dhcp4-overrides"]["route-metric"] == 900


def test_secondary_metric_defaults_to_900_and_is_overridable():
    assert npp.render({"secondary_macs": ["aa:bb:cc:dd:ee:ff"]}).count(
        "route-metric: 900") == 1
    assert npp.render({"secondary_macs": ["aa:bb:cc:dd:ee:ff"],
                       "secondary_metric": 1200}).count(
        "route-metric: 1200") == 1


def test_render_is_valid_yaml_and_empty_ok():
    assert yaml.safe_load(npp.render({}))["network"]["ethernets"] in (None, {})
