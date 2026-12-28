"""Contract + hermetic unit tests for the fleet egress fallback (role 85).

No network, no nmcli, no live files: this checks the decision logic, the
renderer parsers, and the IaC shape that makes a fresh machine recover after a
gateway outage.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys

import yaml
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles" / "85-fleet-egress-fallback"
DEFAULTS = (ROLE / "defaults" / "main.yml").read_text()
TASKS = (ROLE / "tasks" / "main.yml").read_text()
PLAYBOOK = (ROOT / "playbook-fleet-egress-fallback.yml").read_text()
NODE_PLAYBOOK = (ROOT / "playbook-node.yml").read_text()
INVENTORY = (ROOT / "inventory.ini").read_text()
GROUP_VARS = (ROOT / "group_vars" / "wifi_fallback.yml").read_text()
CONFIG_TEMPLATE = (ROLE / "templates" / "egress-fallback.json.j2").read_text()


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


fef = _load("fleet_egress_fallback", "scripts/fleet/fleet_egress_fallback.py")
lan = _load("fleet_lan_inventory", "scripts/fleet/fleet_lan_inventory.py")


# ─────────────────────────────────────────────────────────── routing helpers
def test_parse_default_routes_and_pick_gateway():
    raw = json.dumps([
        {"dst": "default", "gateway": "192.0.2.2.1", "dev": "enx0", "metric": 100},
        {"dst": "default", "gateway": "192.0.2.43.1", "dev": "wlp3s0", "metric": 600},
        {"dst": "default", "dev": "fips0"},
    ])
    routes = fef.parse_default_routes(raw)
    assert len(routes) == 3
    assert fef.pick_gateway(routes, "enx0") == "192.0.2.2.1"
    assert fef.pick_gateway(routes, "wlp3s0") == "192.0.2.43.1"
    assert fef.pick_gateway(routes, "missing") is None
    assert fef.route_metric(routes, "wlp3s0") == 600


def test_parse_default_routes_tolerates_bad_json():
    assert fef.parse_default_routes("not json") == []


def test_interface_filtering():
    assert fef.is_wifi_iface("wlp3s0")
    assert not fef.is_wifi_iface("enx00e04c")
    assert fef.excluded("fips0", ["fips"])
    assert fef.excluded("docker0", ["docker"])
    assert not fef.excluded("enx0", ["docker", "fips"])


# ──────────────────────────────────────────────────────────────── decision
CFG = {"fail_threshold": 2, "recover_threshold": 3}


def test_decide_waits_before_activating():
    assert fef.decide({}, False, False, CFG) == ("wait", 1, 0)
    assert fef.decide({"fail_count": 1}, False, False, CFG) == ("activate", 2, 0)


def test_decide_is_silent_while_primary_is_healthy():
    assert fef.decide({"fail_count": 1}, True, True, CFG) == ("noop", 0, 0)


def test_decide_deactivates_after_recovery_hysteresis():
    state = {"active": True}
    assert fef.decide(state, True, True, CFG) == ("keep", 0, 1)
    assert fef.decide({"active": True, "recover_count": 2}, True, True, CFG) == (
        "deactivate", 0, 3)


def test_decide_keeps_fallback_when_primary_still_dead():
    assert fef.decide({"active": True, "recover_count": 2}, False, True, CFG) == (
        "keep", 0, 0)


# ─────────────────────────────────────────────────────────── SSID parsers
def test_parse_nm_wifi_list():
    raw = "Pixel_9040:62\nTollGate-1:90\n:0\nPixel_9040:55\n"
    assert fef.parse_nm_wifi_list(raw) == ["Pixel_9040", "TollGate-1"]


def test_parse_iw_scan():
    raw = "BSS 00:11:22:33:44:55\n\tSSID: Pixel_9040\n\tfreq: 2437\n"
    assert fef.parse_iw_scan(raw) == ["Pixel_9040"]


def test_parse_wpa_networks():
    raw = ("network id / ssid / bssid / flags\n"
           "0\tPixel_9040\tany\t\n"
           "1\tdead-gateway\tany\t[CURRENT]\n")
    nets = fef.parse_wpa_networks(raw)
    assert nets[0] == {"id": "0", "ssid": "Pixel_9040"}
    assert nets[1]["id"] == "1"


# ───────────────────────────────────────────────────────────── LAN discovery
def test_parse_inventory_merges_hermes_and_fleet(tmp_path):
    inv = tmp_path / "inventory.ini"
    inv.write_text(
        "[fleet]\n"
        "node-f ansible_host=192.0.2.2.20 ansible_user=fleet "
        "ansible_ssh_private_key_file=~/.ssh/id_ed25519\n"
        "[hermes]\n"
        "node-f\n"
        "node-c ansible_host=203.0.113.128.219 ansible_user=debian\n")
    parsed = lan.parse_inventory(inv)
    assert parsed["node-f"]["ansible_host"] == "192.0.2.2.20"
    assert parsed["node-f"]["ansible_user"] == "fleet"
    assert parsed["node-c"]["ansible_user"] == "debian"


def test_map_node_aliases():
    assert lan.map_node("fleet-DQ05proplus") == "node-b"
    assert lan.map_node("CobradorWave") == "node-a"
    assert lan.map_node("node-f.local") == "node-f"
    assert lan.map_node("unknown") is None


# ────────────────────────────────────────────────────────────── IaC shape
def test_role_is_wired_into_the_focused_playbook_and_node_converge():
    assert "hosts: hermes" in PLAYBOOK
    assert "- role: 85-fleet-egress-fallback" in PLAYBOOK
    assert "- 85-fleet-egress-fallback" in NODE_PLAYBOOK


def test_role_ships_profile_watchdog_and_units():
    for name in ("fleet_egress_fallback.py", "wifi_profiles_apply.py"):
        assert (ROOT / "scripts" / "fleet" / name).is_file()
    assert "fleet_egress_fallback.py" in TASKS
    assert "wifi_profiles_apply.py" in TASKS
    assert "hermes-egress-fallback.service" in TASKS
    assert "hermes-egress-fallback.timer" in TASKS


def test_fallback_defaults_are_safe_and_self_gating():
    assert "fleet_egress_fallback_enabled: false" in DEFAULTS
    assert "StarGate" in DEFAULTS
    assert "Pixel_9040" in DEFAULTS
    assert "fleet_egress_fallback_activate: \"deferred\"" in DEFAULTS
    assert "select('match', '^wl')" in TASKS


def test_inventory_opts_in_the_wifi_laptops():
    assert "[wifi_fallback]" in INVENTORY
    section = INVENTORY.split("[wifi_fallback]", 1)[1].split("[", 1)[0]
    for node in ("node-a", "node-e", "node-f", "node-g"):
        assert node in section
    assert "fleet_egress_fallback_enabled: true" in GROUP_VARS
    assert "Pixel_9040" in GROUP_VARS
    assert "wifi_uplink_guard_enabled: false" in GROUP_VARS


def test_never_uses_netplan_apply_or_stores_the_psk_in_config():
    assert "netplan apply" not in TASKS
    # The runtime config carries the SSID/policy, never the pre-shared key.
    assert "psk" not in CONFIG_TEMPLATE.lower()


# ───────────────────────────────────────────────────── probe / state helpers
def test_safe_config_never_exposes_a_psk():
    cfg = {"ssid": "Pixel_9040", "metric": 50, "psk": "should-not-leak"}
    safe = fef.safe_config(cfg)
    assert safe["ssid"] == "Pixel_9040"
    assert "psk" not in json.dumps(safe).lower()


def test_probe_interface_tries_ips_and_resolved_hosts(monkeypatch):
    calls = []
    monkeypatch.setattr(fef, "tcp_probe",
                        lambda iface, host, port, timeout: calls.append(host) or True)
    monkeypatch.setattr(fef, "resolve_host", lambda host: ["203.0.113.9"])
    res = fef.probe_interface("wlp3s0", {
        "probe_ips": ["1.1.1.1"], "probe_hosts": ["provider.example"],
        "probe_port": 443, "probe_timeout_s": 1})
    assert res["ok"] is True
    assert calls == ["1.1.1.1", "203.0.113.9"]


def test_saved_routes_excludes_the_fallback_interface(monkeypatch):
    monkeypatch.setattr(fef, "default_routes", lambda: [
        {"dev": "enx0", "gateway": "192.0.2.2.1", "metric": 100},
        {"dev": "wlp3s0", "gateway": "192.0.2.43.1", "metric": 600},
    ])
    saved = fef.saved_routes_for_others("wlp3s0", {})
    assert saved == [{"dev": "enx0", "gateway": "192.0.2.2.1", "metric": 100}]


def test_nm_manages_is_false_when_nmcli_is_absent(monkeypatch):
    monkeypatch.setattr(fef, "nm_present", lambda: False)
    assert fef.nm_manages("wlp3s0") is False


def test_make_targets_and_rescue_wrapper_are_installed():
    makefile = (ROOT / "Makefile").read_text()
    for target in ("egress-discover", "egress-check", "egress-canary",
                   "egress-apply", "egress-verify", "egress-rollback",
                   "egress-fix"):
        assert f"\n{target}:" in makefile, f"missing make target {target}"
    wrapper = ROOT / "scripts" / "fleet" / "egress_rescue.sh"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK), "egress_rescue.sh must be executable"
    subprocess.run(["bash", "-n", str(wrapper)], check=True)


def test_wrapper_uses_profiles_env_and_keeps_secrets_out_of_argv():
    text = (ROOT / "scripts" / "fleet" / "egress_rescue.sh").read_text()
    assert "FLEET_WIFI_FALLBACK_PROFILES" in text
    assert "need_profiles" in text
    assert "--psk" not in text
    assert "ansible_ssh_common_args=" not in text


def test_generated_inventory_carries_ansible_ssh_args(tmp_path):
    kh = tmp_path / "known_hosts"
    out = tmp_path / "fleet-lan.ini"
    lan.write_inventory(out, {
        "node-f": {"ansible_host": "192.0.2.2.20", "ansible_user": "fleet",
                 "key": "/home/fleet/.ssh/id_ed25519"},
    }, str(kh))
    text = out.read_text()
    assert "ansible_host=192.0.2.2.20" in text
    assert "ansible_ssh_common_args=" in text
    assert "StrictHostKeyChecking=accept-new" in text
    assert f"UserKnownHostsFile={kh}" in text
    assert kh.is_file()
    assert (kh.stat().st_mode & 0o777) == 0o600


def test_wrapper_shares_known_hosts_with_discovery():
    text = (ROOT / "scripts" / "fleet" / "egress_rescue.sh").read_text()
    assert "KNOWN_HOSTS=" in text
    assert "--known-hosts" in text
    # Ansible gets the options from the generated inventory / group vars, not -e.
    assert "ansible_ssh_common_args=" not in text


def test_candidates_are_ordered_and_open_hotspots_excluded(monkeypatch):
    monkeypatch.setattr(fef, "configured_ssids", lambda iface: [
        "TollGate-9", "Pixel_9040", "fleet", "fleet-7a",
    ])
    monkeypatch.setattr(fef, "scan_ssids", lambda iface: [
        "TollGate-9", "Pixel_9040", "fleet", "fleet-7a",
    ])
    cfg = {
        "fallback_ssids": ["fleet-7a", "fleet", "Pixel_9040"],
        "exclude_ssids": ["TollGate-*", "tg-*"],
    }
    assert fef.candidate_ssids("wlp3s0", cfg) == [
        "fleet-7a", "fleet", "Pixel_9040",
    ]


def test_candidates_require_a_local_profile_and_visibility(monkeypatch):
    monkeypatch.setattr(fef, "configured_ssids", lambda iface: ["fleet-7a"])
    monkeypatch.setattr(fef, "scan_ssids", lambda iface: ["fleet", "Pixel_9040"])
    cfg = {"fallback_ssids": ["fleet-7a", "fleet", "Pixel_9040"],
           "exclude_ssids": []}
    assert fef.candidate_ssids("wlp3s0", cfg) == []


def test_probe_requires_dns_even_when_ip_works(monkeypatch):
    monkeypatch.setattr(fef, "tcp_probe",
                        lambda iface, host, port, timeout: True)
    monkeypatch.setattr(fef, "resolve_host", lambda host: [])
    res = fef.probe_interface("wlp3s0", {
        "probe_ips": ["1.1.1.1"], "probe_hosts": ["provider.example"],
        "probe_port": 443, "probe_timeout_s": 1, "require_dns": True})
    assert res["ip_ok"] is True
    assert res["dns_ok"] is False
    assert res["ok"] is False


def test_decide_reassociates_when_the_active_fallback_loses_internet():
    assert fef.decide({"active": True}, False, False, CFG) == (
        "reassociate", 0, 0)


def test_role_supports_multiple_independent_aps():
    assert "fleet_egress_fallback_ssids" in DEFAULTS
    assert "FLEET_WIFI_FALLBACK_PROFILES" in DEFAULTS
    assert "fleet-7a" in GROUP_VARS
    assert "fleet" in GROUP_VARS
    assert "StarGate" in GROUP_VARS
    assert "Pixel_9040" in GROUP_VARS
    assert "ansible_ssh_common_args" in GROUP_VARS


def test_wifi_uuid_matches_the_profile_renderer():
    renderer = _load("wifi_profiles_apply_uuidcheck",
                     "scripts/fleet/wifi_profiles_apply.py")
    for ssid in ("fleet", "fleet-7a", "Pixel_9040"):
        assert fef.wifi_uuid(ssid) == renderer._uuid_for(ssid, "psk")


def test_wrapper_validates_profiles_before_ansible():
    text = (ROOT / "scripts" / "fleet" / "egress_rescue.sh").read_text()
    assert "is not valid JSON" in text
    assert "non-empty JSON list" in text
    assert "json.loads" in text


def test_offline_rescue_script_is_wired():
    mk = (ROOT / "Makefile").read_text()
    assert "\negress-offline:" in mk
    script = ROOT / "scripts" / "fleet" / "egress_rescue_offline.sh"
    assert script.is_file()
    assert os.access(script, os.X_OK)
    text = script.read_text()
    assert "trap 'restore_uplink" in text
    assert "EnterSSID-2.4GHz" in text
    assert "make egress-fix" in text
    subprocess.run(["bash", "-n", str(script)], check=True)


def test_parse_wpa_status():
    raw = "bssid=aa:bb\nssid=fleet\nwpa_state=COMPLETED\nip_address=10.0.0.2\n"
    assert fef.parse_wpa_status(raw)["ssid"] == "fleet"
    assert fef.parse_wpa_status(raw)["wpa_state"] == "COMPLETED"


def test_parse_dhcp_gateway_from_onlink_route():
    raw = json.dumps([
        {"dst": "10.107.73.60", "dev": "wlp59s0", "protocol": "dhcp",
         "scope": "link", "metric": 600},
        {"dst": "10.107.73.0/24", "dev": "wlp59s0", "protocol": "kernel",
         "scope": "link"},
    ])
    assert fef.parse_dhcp_gateway(raw, "wlp59s0") == "10.107.73.60"
    assert fef.parse_dhcp_gateway(raw, "other0") is None


def test_networkd_enables_dhcp_routes(tmp_path):
    renderer = _load("wifi_profiles_apply_routes",
                     "scripts/fleet/wifi_profiles_apply.py")
    f = tmp_path / "50-cloud-init.yaml"
    f.write_text("""network:
  version: 2
  wifis:
    wlp3s0:
      dhcp4: true
      dhcp4-overrides:
        use-routes: false
      access-points: {}
""")
    dev, changed, _ = renderer.apply_networkd(
        [{"ssid": "fleet", "key_mgmt": "psk", "psk": "dummy12345"}],
        tmp_path, str(f), "wlp3s0", dry_run=False)
    doc = yaml.safe_load(f.read_text())
    assert doc["network"]["wifis"]["wlp3s0"]["dhcp4-overrides"]["use-routes"] is True
    assert "use-routes" in changed


def test_parse_nm_wifi_signals_keeps_best_per_ssid():
    raw = "StarGate:80\nfleet:40\nStarGate:70\n:50\n"
    assert fef.parse_nm_wifi_signals(raw) == {"StarGate": 80, "fleet": 40}


def test_parse_iw_scan_signals_handles_signal_before_ssid():
    raw = """BSS aa:bb:cc:dd:ee:01(on wlp3s0)
\tfreq: 5180
\tsignal: -70.00 dBm
\tSSID: fleet
BSS aa:bb:cc:dd:ee:02(on wlp3s0)
\tfreq: 2412
\tsignal: -45.00 dBm
\tSSID: StarGate
"""
    assert fef.parse_iw_scan_signals(raw) == {"fleet": -70, "StarGate": -45}


def test_parse_wpa_scan_signals():
    raw = ("aa:bb:cc:dd:ee:01\t5180\t-60\t[WPA2-PSK-CCMP][ESS]\tFRITZ!Box 7490 AS\n"
           "aa:bb:cc:dd:ee:02\t2412\t-80\t[ESS]\tStarGate\n")
    assert fef.parse_wpa_scan_signals(raw) == {
        "FRITZ!Box 7490 AS": -60, "StarGate": -80}


def test_candidates_sort_by_visible_signal_with_configured_tiebreak(monkeypatch):
    monkeypatch.setattr(fef, "configured_ssids", lambda iface: [
        "fleet-7a", "fleet", "Pixel_9040", "StarGate",
    ])
    monkeypatch.setattr(fef, "scan_ssids", lambda iface: [
        "fleet-7a", "fleet", "Pixel_9040", "StarGate",
    ])
    cfg = {
        "fallback_ssids": ["fleet-7a", "fleet", "Pixel_9040", "StarGate"],
        "exclude_ssids": ["TollGate-*", "tg-*"],
    }
    signals = {"fleet-7a": 40, "fleet": 80, "Pixel_9040": 60, "StarGate": 60}
    assert fef.candidate_ssids("wlp3s0", cfg, signals) == [
        "fleet", "Pixel_9040", "StarGate", "fleet-7a",
    ]
