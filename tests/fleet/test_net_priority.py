"""Tests for net_priority (2026-10-13)."""
from __future__ import annotations

import importlib.util
import pathlib
import sys

SPEC = pathlib.Path(__file__).resolve().parents[2] / "scripts/fleet/net_priority.py"
_s = importlib.util.spec_from_file_location("net_priority", SPEC)
np = importlib.util.module_from_spec(_s)
sys.modules["net_priority"] = np
_s.loader.exec_module(np)

CFG = {"wired_metric": 100, "wifi_metric": 600,
       "ethernet_allowlist_macs": ["8c:16:45:0d:6f:c5"]}


def test_parse_devices():
    out = ("enp0s31f6:ethernet:connected:Wired connection 2\n"
           "enx00e04c68:ethernet:connected:enx00e04c68\n"
           "wlp58s0:wifi:connected:EnterSSID-5GHz 1\n")
    devs = np.parse_devices(out)
    assert [d["device"] for d in devs] == ["enp0s31f6", "enx00e04c68", "wlp58s0"]
    assert devs[0]["connection"] == "Wired connection 2"


def test_plan_prefers_allowlisted_and_kills_stray_and_backs_wifi(monkeypatch):
    monkeypatch.setattr(np, "mac_of",
                        lambda d: {"enp0s31f6": "8C:16:45:0D:6F:C5",
                                   "enx00e04c68": "00:e0:4c:68:3d:2d"}.get(d, ""))
    devs = np.parse_devices(
        "enp0s31f6:ethernet:connected:Wired connection 2\n"
        "enx00e04c68:ethernet:connected:stray\n"
        "wlp58s0:wifi:connected:WiFi 1\n")
    actions = {(a["device"]): a for a in np.plan(devs, CFG)}
    assert actions["enp0s31f6"]["action"] == "set-metric"
    assert actions["enp0s31f6"]["metric"] == 100
    assert actions["enx00e04c68"]["action"] == "no-autoconnect"
    assert actions["wlp58s0"]["metric"] == 600


def test_plan_skips_ethernet_without_connection(monkeypatch):
    monkeypatch.setattr(np, "mac_of", lambda d: "")
    devs = np.parse_devices("enxfoo:ethernet:disconnected:\n")
    assert np.plan(devs, CFG) == []
