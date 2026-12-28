"""Unit tests for scripts/fleet/wifi_profiles_apply.py and
scripts/fleet/wifi_uplink_guard.py (t_e7c5d5534f00).

Hermetic: no network, no nmcli, no live files. The NM renderer is checked for
deterministic UUIDs + the trusted passthrough; the networkd renderer is checked
for a merge that preserves existing APs; the guard's classifier is checked
against the open/trusted globs.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


apply_mod = _load("wifi_profiles_apply", "scripts/fleet/wifi_profiles_apply.py")
guard = _load("wifi_uplink_guard", "scripts/fleet/wifi_uplink_guard.py")

NETPLAN = """\
network:
  version: 2
  ethernets: {}
  wifis:
    wlp3s0:
      dhcp4: true
      access-points:
        "EnterSSID-5GHz":
          auth:
            key-management: "psk"
            password: "old"
"""


def test_render_is_deterministic():
    p = {"ssid": "EnterSSID-5GHz", "key_mgmt": "psk", "psk": "pv"}
    assert apply_mod.render(p, 100) == apply_mod.render(p, 100)


def test_render_uuid_is_stable_and_ssid_scoped():
    u1 = apply_mod._uuid_for("EnterSSID-5GHz", "psk")
    u2 = apply_mod._uuid_for("EnterSSID-5GHz", "psk")
    u3 = apply_mod._uuid_for("OtherNet", "psk")
    assert u1 == u2 and u1 != u3


def test_render_sets_trusted_passthrough_and_auth():
    p = {"ssid": "EnterSSID-5GHz", "key_mgmt": "psk", "psk": "pv"}
    doc = yaml.safe_load(apply_mod.render(p, 100))
    u = apply_mod._uuid_for("EnterSSID-5GHz", "psk")
    ap = doc["network"]["wifis"][f"NM-{u}"]["access-points"]["EnterSSID-5GHz"]
    assert ap["auth"]["key-management"] == "psk"
    assert ap["auth"]["password"] == "pv"
    assert ap["networkmanager"]["passthrough"]["connection.autoconnect"] == "true"
    assert ap["networkmanager"]["passthrough"]["connection.autoconnect-priority"] == "100"


def test_render_open_profile_has_no_auth():
    doc = yaml.safe_load(apply_mod.render(
        {"ssid": "OpenNet", "key_mgmt": "none", "psk": ""}, 100))
    u = apply_mod._uuid_for("OpenNet", "none")
    ap = doc["network"]["wifis"][f"NM-{u}"]["access-points"]["OpenNet"]
    assert "auth" not in ap


# ─────────────────────────────────────────── systemd-networkd renderer
def test_networkd_merges_and_preserves_existing_ap(tmp_path):
    f = tmp_path / "00-installer-config.yaml"
    f.write_text(NETPLAN)
    dev, changed, _ = apply_mod.apply_networkd(
        [{"ssid": "EnterSSID-5GHz", "key_mgmt": "psk", "psk": "NEW"},
         {"ssid": "COWORK", "key_mgmt": "psk", "psk": "x"}],
        tmp_path, str(f), "wlp3s0", dry_run=False)
    assert dev == "wlp3s0"
    assert "COWORK" in changed  # existing SSID never overwritten
    assert changed[-1] == "use-routes"
    doc = yaml.safe_load(f.read_text())
    aps = doc["network"]["wifis"]["wlp3s0"]["access-points"]
    assert aps["EnterSSID-5GHz"]["auth"]["password"] == "old"
    assert aps["COWORK"]["auth"]["password"] == "x"


def test_networkd_is_idempotent(tmp_path):
    f = tmp_path / "50-cloud-init.yaml"
    f.write_text(NETPLAN)
    prof = [{"ssid": "COWORK", "key_mgmt": "psk", "psk": "x"}]
    assert "COWORK" in apply_mod.apply_networkd(prof, tmp_path, str(f), "wlp3s0", False)[1]
    assert apply_mod.apply_networkd(prof, tmp_path, str(f), "wlp3s0", False)[1] == []


def test_networkd_dry_run_writes_nothing(tmp_path):
    f = tmp_path / "50-cloud-init.yaml"
    f.write_text(NETPLAN)
    apply_mod.apply_networkd([{"ssid": "COWORK", "key_mgmt": "psk", "psk": "x"}],
                             tmp_path, str(f), "wlp3s0", dry_run=True)
    assert "COWORK" not in f.read_text()


def test_guard_and_policy_agree_on_open_ssids():
    open_pats = ["TollGate-*", "tg-*", "tollgate-*", "berlin.freifunk.net"]
    cfg = {"trusted_ssids": [], "trusted_patterns": ["EnterSSID-*"],
           "open_patterns": open_pats}
    for ssid in ("TollGate-1C73", "tg-guest", "tollgate-8CGG", "berlin.freifunk.net"):
        assert guard.classify(ssid, cfg) == "open"
    assert guard.classify("EnterSSID-5GHz", cfg) == "trusted"
    assert guard.classify("Someplace", cfg) == "other"


def test_networkd_update_existing_refreshes_a_rotated_psk(tmp_path):
    f = tmp_path / "50-cloud-init.yaml"
    f.write_text(NETPLAN)
    dev, changed, results = apply_mod.apply_networkd(
        [{"ssid": "EnterSSID-5GHz", "key_mgmt": "psk", "psk": "NEW"}],
        tmp_path, str(f), "wlp3s0", dry_run=False, update_existing=True)
    assert dev == "wlp3s0"
    assert "EnterSSID-5GHz" in changed
    assert results[0]["status"] == "updated"
    doc = yaml.safe_load(f.read_text())
    assert doc["network"]["wifis"]["wlp3s0"]["access-points"][
        "EnterSSID-5GHz"]["auth"]["password"] == "NEW"


def test_networkd_update_existing_is_idempotent(tmp_path):
    f = tmp_path / "50-cloud-init.yaml"
    f.write_text(NETPLAN)
    prof = [{"ssid": "EnterSSID-5GHz", "key_mgmt": "psk", "psk": "old"}]
    apply_mod.apply_networkd(prof, tmp_path, str(f), "wlp3s0", dry_run=False,
                             update_existing=True)
    assert apply_mod.apply_networkd(
        prof, tmp_path, str(f), "wlp3s0", dry_run=False,
        update_existing=True)[1] == []
