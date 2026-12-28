"""Unit tests for scripts/fleet/wifi_netplan_policy.py (t_e7c5d5534f00).

Hermetic: no nmcli, no live netplan — patch_netplan is exercised on a temp file
that mirrors the real /etc/netplan/90-NM-*.yaml shape.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "wifi_netplan_policy.py"


def _load():
    spec = importlib.util.spec_from_file_location("wifi_netplan_policy", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


policy = _load()

NETPLAN = """\
network:
  version: 2
  wifis:
    NM-abc:
      renderer: NetworkManager
      match:
        name: "wlp58s0"
      dhcp4: true
      dhcp6: true
      access-points:
        "EnterSSID-5GHz":
          auth:
            key-management: "psk"
            password: "x"
          networkmanager:
            uuid: "abc"
            name: "EnterSSID-5GHz"
            passthrough:
              ipv6.addr-gen-mode: "default"
              proxy._: ""
      networkmanager:
        uuid: "abc"
        name: "EnterSSID-5GHz"
"""


def test_classify_prefers_open_and_matches_globs():
    open_pats = ["TollGate-*", "tg-*", "tollgate-*"]
    assert policy.classify("TollGate-1C73", ["EnterSSID-*"], open_pats) == "open"
    assert policy.classify("tg-guest", ["EnterSSID-*"], open_pats) == "open"
    assert policy.classify("tollgate-8CGG", [], open_pats) == "open"
    assert policy.classify("EnterSSID-5GHz", ["EnterSSID-*"], open_pats) == "trusted"
    assert policy.classify("SomeCafe", ["EnterSSID-*"], open_pats) == "other"


def test_patch_netplan_sets_trusted_priority_and_preserves_keys(tmp_path):
    f = tmp_path / "90-NM-abc.yaml"
    f.write_text(NETPLAN)
    changed = policy.patch_netplan(f, "abc", "EnterSSID-5GHz",
                                   autoconnect=True, priority=100)
    assert changed is True
    doc = yaml.safe_load(f.read_text())
    pt = (doc["network"]["wifis"]["NM-abc"]["access-points"]["EnterSSID-5GHz"]
          ["networkmanager"]["passthrough"])
    assert pt["connection.autoconnect"] == "true"
    assert pt["connection.autoconnect-priority"] == "100"
    assert pt["ipv6.addr-gen-mode"] == "default"   # pre-existing key preserved
    assert pt["proxy._"] == ""


def test_patch_netplan_is_idempotent(tmp_path):
    f = tmp_path / "90-NM-abc.yaml"
    f.write_text(NETPLAN)
    assert policy.patch_netplan(f, "abc", "EnterSSID-5GHz", True, 100) is True
    assert policy.patch_netplan(f, "abc", "EnterSSID-5GHz", True, 100) is False


def test_patch_netplan_open_priority(tmp_path):
    f = tmp_path / "90-NM-abc.yaml"
    f.write_text(NETPLAN)
    policy.patch_netplan(f, "abc", "EnterSSID-5GHz", True, -100)
    doc = yaml.safe_load(f.read_text())
    pt = (doc["network"]["wifis"]["NM-abc"]["access-points"]["EnterSSID-5GHz"]
          ["networkmanager"]["passthrough"])
    assert pt["connection.autoconnect-priority"] == "-100"


def test_patch_netplan_writes_backup_on_change(tmp_path):
    f = tmp_path / "90-NM-abc.yaml"
    f.write_text(NETPLAN)
    policy.patch_netplan(f, "abc", "EnterSSID-5GHz", True, 100)
    assert (tmp_path / "90-NM-abc.yaml.bak-wifi-policy").exists()


def test_patch_netplan_unknown_uuid_raises(tmp_path):
    f = tmp_path / "90-NM-abc.yaml"
    f.write_text(NETPLAN)
    try:
        policy.patch_netplan(f, "nope", "EnterSSID-5GHz", True, 100)
    except RuntimeError:
        return
    raise AssertionError("expected RuntimeError for an unknown uuid")
