"""Contract tests for roles/71-wifi-uplink-guard (t_e7c5d5534f00).

Assert the IaC *shape*: a fresh machine must get the policy + watchdog + shared
profiles from `git clone` + `ansible-playbook`, the open-hotspot patterns that
caused the incident are the ones we deprioritise, and the case is wired into a
focused playbook.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles" / "71-wifi-uplink-guard"
DEFAULTS = (ROLE / "defaults" / "main.yml").read_text()
TASKS = (ROLE / "tasks" / "main.yml").read_text()
PLAYBOOK = (ROOT / "playbook-wifi-uplink-guard.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()
FLEET = ROOT / "scripts" / "fleet"


def test_role_is_wired_into_a_focused_playbook():
    assert "- 71-wifi-uplink-guard" in PLAYBOOK
    assert "hosts: hermes" in PLAYBOOK


def test_role_ships_policy_watchdog_and_replication():
    for name in ("wifi_netplan_policy.py", "wifi_uplink_guard.py",
                 "wifi_profiles_apply.py", "wifi_profiles_export.py"):
        assert (FLEET / name).is_file(), f"missing scripts/fleet/{name}"
        assert name in TASKS, f"{name} not installed by the role"


def test_open_hotspot_patterns_are_the_incident_ones():
    # The SSIDs that took the box offline must be the ones deprioritised.
    for pat in ("TollGate-*", "tg-*", "tollgate-*", "berlin.freifunk.net",
                "BER-Portal", "FOSDEM", "_Free_Wifi_Berlin", "Geekz.open"):
        assert pat in DEFAULTS, f"open pattern {pat} missing from defaults"
    assert "EnterSSID-*" in DEFAULTS, "trusted pattern EnterSSID-* missing"


def test_open_priority_is_a_last_resort():
    assert "wifi_open_priority: -100" in DEFAULTS
    assert "wifi_trusted_priority: 100" in DEFAULTS


def test_role_owns_the_nm_autojoin_guard():
    assert "state/networkmanager/no-tollgate-auto.conf" in TASKS
    assert (ROOT / "state" / "networkmanager" / "no-tollgate-auto.conf").is_file()


def test_role_is_self_gating_so_it_is_fleet_safe():
    # Off by default; only opt-in hosts do work.
    assert "wifi_uplink_guard_enabled: false" in DEFAULTS
    assert "wifi_sync_shared_profiles: false" in DEFAULTS


def test_inventory_opts_in_the_affected_laptops():
    node-a = [ln for ln in INVENTORY.splitlines() if ln.startswith("node-a ")]
    assert node-a, "node-a host line not found"
    # Role 85 now owns failure-triggered failover (including the hotspot), so the
    # old trusted-SSID watchdog is disabled to avoid two watchdogs fighting.
    assert "wifi_uplink_guard_enabled=false" in node-a[0]
    for laptop in ("node-e", "node-f", "node-g"):
        line = next((ln for ln in INVENTORY.splitlines()
                     if ln.startswith(laptop + " ")), None)
        assert line, f"{laptop} host line not found"
        assert "wifi_sync_shared_profiles=true" in line, \
            f"{laptop} must receive the shared wifi profiles"


def test_shared_profiles_are_never_stored_in_the_repo():
    # The export/apply path secrets live only in OpenBao + root netplan; no PSK
    # may appear in any tracked role/script file.
    for path in list(ROLE.rglob("*")) + list(FLEET.glob("wifi_*.py")):
        if path.is_file() and path.suffix in (".py", ".yml", ".j2", ".md", ".conf"):
            text = path.read_text(errors="replace")
            assert "password: \"pv\"" not in text
            assert "psk\": \"" not in text  # no inline literal psk assignment
