"""Tests for netns_guard (2026-10-13)."""
from __future__ import annotations

import importlib.util
import pathlib
import sys

SPEC = pathlib.Path(__file__).resolve().parents[2] / "scripts/fleet/netns_guard.py"
_s = importlib.util.spec_from_file_location("netns_guard", SPEC)
ng = importlib.util.module_from_spec(_s)
sys.modules["netns_guard"] = ng
_s.loader.exec_module(ng)


def test_virtual_prefixes_are_not_physical(monkeypatch):
    # even if a device backlink existed, veth/lo/etc. are virtual by name
    monkeypatch.setattr(ng.pathlib.Path, "exists", lambda self: True)
    assert ng.is_physical("veth123") is False
    assert ng.is_physical("br-abcd") is False
    assert ng.is_physical("lo") is False


def test_physical_requires_device_backlink(monkeypatch):
    monkeypatch.setattr(ng.pathlib.Path, "exists", lambda self: False)
    assert ng.is_physical("enp0s31f6") is False
    monkeypatch.setattr(ng.pathlib.Path, "exists", lambda self: True)
    assert ng.is_physical("enp0s31f6") is True


def test_find_anomalies_flags_physical_in_unexpected_netns(monkeypatch):
    monkeypatch.setattr(ng, "list_netns", lambda: ["probe_router", "benchnet"])
    monkeypatch.setattr(ng, "netns_links",
                        lambda ns: {"probe_router": ["lo", "enp0s31f6", "vethX"],
                                    "benchnet": ["vethY"]}[ns])
    monkeypatch.setattr(ng, "is_physical", lambda i: i == "enp0s31f6")
    out = ng.find_anomalies(expected_netns=[])
    assert out == [{"netns": "probe_router", "iface": "enp0s31f6"}]


def test_expected_netns_is_exempt(monkeypatch):
    monkeypatch.setattr(ng, "list_netns", lambda: ["lab"])
    monkeypatch.setattr(ng, "netns_links", lambda ns: ["enp0s31f6"])
    monkeypatch.setattr(ng, "is_physical", lambda i: True)
    assert ng.find_anomalies(expected_netns=["lab"]) == []
