"""Contract checks for the node-g/node-f host netplan roles."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(path: str) -> str:
    return (ROOT / path).read_text()


def test_node-g_dhcp_and_heartbeat_without_blanket_apply() -> None:
    netplan = read("roles/node-g_network/files/10-enp0s25.yaml")
    assert "enp0s25" in netplan
    assert "dhcp4: true" in netplan
    assert "optional: true" in netplan
    tasks = read("roles/node-g_network/tasks/main.yml")
    assert "netplan generate" in tasks
    assert "networkctl reconfigure enp0s25" in tasks
    assert "ansible.builtin.command: netplan apply" not in tasks
    assert "fleet-heartbeat.timer" in tasks


def test_node-f_fleet_lab_and_route_without_blanket_apply() -> None:
    fleet = read("roles/node-f_netplan/files/60-usb-eth.yaml")
    assert "6c:6e:07:50:cd:79" in fleet
    assert "6c:6e:07:50:c3:3b" in fleet
    assert "route-metric: 100" in fleet
    assert "192.0.2.50.1/32" in fleet
    lab = read("roles/node-f_netplan/files/65-no-default-on-usb-lab.yaml")
    assert "9c:69:d3:ca:3c:fe" in lab
    assert "use-routes: false" in lab
    unit = read("roles/node-f_netplan/files/node-f-route.service")
    assert "192.0.2.2.4/32" in unit
    assert "scope link" in unit
    assert "metric 50" in unit
    tasks = read("roles/node-f_netplan/tasks/main.yml")
    assert "netplan generate" in tasks
    assert "node-f-route.service" in tasks
    assert "ip route replace 192.0.2.2.4/32 dev wlp59s0 scope link metric 50" in tasks
    assert "ansible.builtin.command: netplan apply" not in tasks
    assert "70-wifi-routes" not in tasks


def test_playbook_has_both_hosts() -> None:
    playbook = read("playbooks/host-netplan.yml")
    assert "hosts: node-g" in playbook
    assert "hosts: node-f" in playbook
    assert "node-g_network" in playbook
    assert "node-f_netplan" in playbook
