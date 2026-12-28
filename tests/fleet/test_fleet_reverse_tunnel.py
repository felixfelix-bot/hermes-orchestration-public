"""95-fleet-reverse-tunnel: opt-in, loopback-only break-glass tunnel."""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "roles" / "95-fleet-reverse-tunnel"


def test_disabled_by_default():
    d = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
    assert d["fleet_reverse_tunnel_enabled"] is False
    assert d["fleet_reverse_tunnel_port"] == 2222
    assert d["fleet_reverse_tunnel_remote_ssh_port"] == 22


def test_template_is_loopback_only_and_restarting():
    s = (ROLE / "templates" / "fleet-reverse-tunnel.service.j2").read_text()
    assert ("-R 127.0.0.1:{{ fleet_reverse_tunnel_port }}:"
            "127.0.0.1:{{ fleet_reverse_tunnel_remote_ssh_port }}") in s
    assert "Restart=always" in s
    assert "IdentitiesOnly=yes" in s
    assert "BatchMode=yes" in s
    assert "0.0.0.0" not in s, "the remote bind must never be exposed publicly"


def test_node-f_inventory_is_direct_and_enables_the_tunnel():
    inv = (ROOT / "inventory.ini").read_text()
    line = next(l for l in inv.splitlines() if l.startswith("node-f "))
    assert "ProxyJump" not in line, (
        "node-f must be reachable directly over FIPS, not via node-a")
    assert "ansible_ssh_private_key_file=~/.ssh/id_rsa" in line, (
        "T14 has no ~/.ssh/id_fleet; the working key is id_rsa")
    assert "fleet_reverse_tunnel_enabled=true" in line
    assert "fleet_reverse_tunnel_host=203.0.113.128.219" in line
    assert "fleet_reverse_tunnel_user=debian" in line
    assert "fleet_reverse_tunnel_key=id_fleet" in line


def test_fleet_inventory_ssh_paths_are_direct():
    inv = (ROOT / "inventory.ini").read_text()
    for line in inv.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";", "[")):
            continue
        if "fleet_node=" in line or line.startswith(("node-f ", "mt6000 ")):
            assert "ProxyJump" not in line, (
                f"fleet host uses a jump dependency: {stripped.split()[0]}")


def test_node-b_management_uses_fips_and_controller_key():
    host_vars = yaml.safe_load((ROOT / "host_vars/node-b.yml").read_text())
    assert host_vars["ansible_host"] == "fd00:db8::1"
    assert host_vars["ansible_ssh_private_key_file"] == "~/.ssh/id_rsa"
    inv = (ROOT / "inventory.ini").read_text()
    line = next(l for l in inv.splitlines() if l.startswith("node-b "))
    assert "ansible_ssh_private_key_file=~/.ssh/id_rsa" in line
    assert "192.0.2.2.38" not in host_vars["ansible_host"]
