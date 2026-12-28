"""Pins for role 90-mptcp-client wiring and the FRITZ upstream ingress."""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "roles" / "90-mptcp-client"


def _group_var(name: str) -> dict:
    return yaml.safe_load((ROOT / "group_vars" / name).read_text())


def test_role_files_exist():
    for rel in (
        "defaults/main.yml",
        "tasks/main.yml",
        "handlers/main.yml",
        "templates/ss-local.json.j2",
        "templates/selector.json.j2",
        "templates/mptcp-client.service.j2",
        "templates/mptcp-client-select.service.j2",
        "templates/mptcp-client-select.timer.j2",
    ):
        assert (ROLE / rel).is_file(), rel


def test_role_is_disabled_by_default_and_enabled_for_the_group():
    defaults = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert defaults["mptcp_client_enabled"] is False
    for prefix in ("wg", "tun", "tailscale", "zt", "vxlan"):
        assert prefix in defaults["mptcp_client_exclude_prefixes"]
    group = _group_var("mptcp_clients.yml")
    assert group["mptcp_client_enabled"] is True
    assert group["mptcp_client_server"] == "167.235.218.44"
    assert group["mptcp_client_port"] == 65101


def test_inventory_group_enables_reachable_hosts():
    inv = (ROOT / "inventory.ini").read_text()
    assert "[mptcp_clients]" in inv
    block = inv.split("[mptcp_clients]", 1)[1].split("\n[", 1)[0]
    hosts = {line.strip() for line in block.splitlines()
             if line.strip() and not line.strip().startswith("#")}
    assert {"node-f", "node-a", "node-e", "node-g", "node-b",
            "node-c", "node-d"} <= hosts


def test_playbooks_wire_the_role():
    target = (ROOT / "playbook-mptcp-client.yml").read_text()
    assert "hosts: mptcp_clients" in target
    assert "90-mptcp-client" in target
    node = (ROOT / "playbook-node.yml").read_text()
    assert "- 90-mptcp-client" in node


def test_ss_local_template_uses_the_openbao_key_without_repo_secret():
    tmpl = (ROLE / "templates" / "ss-local.json.j2").read_text()
    assert "mptcp_client_key" in tmpl
    assert '"key"' in tmpl
    tasks = (ROLE / "tasks" / "main.yml").read_text()
    assert "fleet_secret.py" in tasks
    assert "no_log: true" in tasks
    # The repo itself carries no Shadowsocks key value.
    for path in list(ROLE.rglob("*")) + [ROOT / "group_vars" / "mptcp_clients.yml"]:
        if path.is_file():
            text = path.read_text()
            assert "shadowsocks_key" not in text or "mptcp_client_key_field" in text
            assert "\"key\": \"" not in text


def test_fritz_ssid_is_a_fleet_upstream_candidate_below_primary():
    wifi = _group_var("wifi_fallback.yml")
    assert "FRITZ!Box 7490 AS" in wifi["fleet_egress_fallback_ssids"]
    assert "FRITZ!Box 7490 AS" in wifi["wifi_trusted_ssids"]
    assert wifi["fleet_egress_fallback_ssids"][-1] == "FRITZ!Box 7490 AS"
    assert wifi["wifi_trusted_ssids"][-1] == "FRITZ!Box 7490 AS"
    gw = _group_var("fleet_gateways.yml")
    uplinks = {u["ssid"]: u for u in gw["mt6000_wifi_uplinks"]}
    assert "FRITZ!Box 7490 AS" in uplinks
    assert uplinks["FRITZ!Box 7490 AS"]["priority"] > max(
        u["priority"] for s, u in uplinks.items() if s != "FRITZ!Box 7490 AS")
    role85 = yaml.safe_load(
        (ROOT / "roles" / "85-fleet-egress-fallback" / "defaults" / "main.yml").read_text())
    assert "FRITZ!Box 7490 AS" in role85["fleet_egress_fallback_ssids"]
