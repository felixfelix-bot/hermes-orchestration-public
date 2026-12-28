"""Topology exporter + 97-topology-exporter role contracts."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/topology_exporter.py"

spec = importlib.util.spec_from_file_location("topology_exporter", SCRIPT)
assert spec and spec.loader
texp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(texp)

METRIC_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})?\s+\S+$")

MT_UP = """__OMR__
openmptcprouter.wan3.state='down'
openmptcprouter.wan4.state='up'
openmptcprouter.wwan5.state='down'
openmptcprouter.wwan24.state='down'
__MPTCP__
192.0.2.2.6 id 12 subflow fullmesh dev lan5
__NEIGH__
__IW__
\tInterface phy1-sta0
\t\ttype managed
\tInterface phy0-ap1
\t\tssid TollGate-MT6000
\t\ttype AP
\tInterface phy0-ap0
\t\tssid hermes-lan
\t\ttype AP
__IFACE__
lan2 0 lan3 0 lan4 0 lan5 1 eth1 1
"""

ROUTER_9BD4 = """__HOST__
tollgate-9BD4
GL.iNet GL-MT3000
__ADDR__
eth0 UP 192.0.2.50.205/24
br-private UP 192.0.2.98.1/24
br-lan UP 192.0.2.1.1/24
__ROUTE__
default via 192.0.2.50.1 dev eth0
__NEIGH__
__LINK__
eth0 1 eth1 1 wan - lan -
__IW__
\tInterface phy0-sta0
\t\tssid TollGate-MT6000
\t\ttype managed
"""

ROUTER_WE84_DOWN = """__HOST__
tollgate-WE84
COMFAST CF-WR632AX
__ADDR__
br-lan UP 192.0.2.63.1/24
br-private UP 192.0.2.64.1/24
__ROUTE__
__NEIGH__
__LINK__
eth0 - eth1 - wan 1 lan 1
__IW__
"""

X280 = """__IFACE__
wlp59s0 1 192.0.2.2.12/24
enx6c6e0750c33b 1 192.0.2.98.201/24
enx9c69d3ca3cfe 1 192.0.2.63.244/24
__ROUTE__
default via 192.0.2.2.1 dev wlp59s0
"""


def _fake_ssh(host, key, script, user="root", timeout=10):
    if host == texp.MT6000_HOST:
        return MT_UP
    if host == texp.ROUTER_9BD4_HOST:
        return ROUTER_9BD4
    if host == texp.ROUTER_WE84_HOST:
        return ROUTER_WE84_DOWN
    if host == texp.X280_HOST:
        return X280
    return ""


def _metrics(text: str) -> list[str]:
    lines = [l for l in text.splitlines() if l and not l.startswith("#")]
    for line in lines:
        assert METRIC_RE.match(line), line
    return lines


def test_collect_marks_active_and_inactive_paths(monkeypatch):
    monkeypatch.setattr(texp, "_ssh", _fake_ssh)
    monkeypatch.setattr(texp, "_ssh_we84_via_node-f", lambda: ROUTER_WE84_DOWN)
    out = texp.collect()
    _metrics(out)
    assert 'hermes_topology_edge_up{from="mt6000",to="enterssid",via="lan5/wan4",kind="wan",active="1"} 1' in out
    assert 'hermes_topology_edge_up{from="mt6000",to="stargate",via="phy1-sta0/wwan5",kind="wan",active="0"} 0' in out
    assert 'hermes_topology_edge_up{from="mt6000",to="nr7101",via="lan3/wan3",kind="wan",active="0"} 0' in out
    # bond-server path is reached through the WANs, active while MPTCP exists
    assert 'hermes_topology_edge_up{from="mt6000",to="bond-server",via="tun0→mqvpn0",kind="bond",active="1"} 1' in out
    assert 'hermes_topology_edge_up{from="bond-server",to="internet",via="eth0",kind="internet",active="1"} 1' in out
    # 9BD4 present, WE84 WAN has no default -> inactive; LAN-side edges active
    assert 'hermes_topology_edge_up{from="hermes-lan",to="tollgate-9bd4",via="eth0 192.0.2.50.205",kind="lan",active="1"} 1' in out
    assert 'hermes_topology_edge_up{from="tollgate-9bd4",to="node-f-lan98",via="eth1 192.0.2.98.1",kind="lan",active="1"} 1' in out
    assert 'hermes_topology_edge_up{from="hermes-lan",to="tollgate-we84",via="wan",kind="lan",active="0"} 0' in out
    assert 'hermes_topology_edge_up{from="tollgate-we84",to="node-f-lan63",via="br-lan 192.0.2.63.1",kind="lan",active="1"} 1' in out
    assert 'hermes_topology_node_up{id="tollgate-we84-wan"' in out
    # node-f wired NICs and wifi
    assert 'hermes_topology_edge_up{from="node-f",to="node-f-lan98",via="enx6c6e0750c33b",kind="nic",active="1"} 1' in out
    assert 'hermes_topology_edge_up{from="node-f",to="node-f-lan63",via="enx9c69d3ca3cfe",kind="nic",active="1"} 1' in out
    assert 'hermes_topology_edge_up{from="node-f",to="enterssid",via="wlp59s0",kind="wifi",active="1"} 1' in out


def test_collect_degrades_when_mt6000_unreachable(monkeypatch):
    monkeypatch.setattr(texp, "_ssh", lambda *a, **k: "")
    monkeypatch.setattr(texp, "_ssh_we84_via_node-f", lambda: "")
    out = texp.collect()
    _metrics(out)
    assert 'hermes_topology_node_up{id="mt6000"' in out
    assert re.search(r'hermes_topology_node_up\{id="mt6000".*\} 0', out)
    # no falsely-active WAN edge
    assert 'from="mt6000",to="enterssid",via="lan5/wan4",kind="wan",active="0"} 0' in out


def test_role_and_playbook_exist():
    assert (ROOT / "roles/97-topology-exporter/defaults/main.yml").is_file()
    assert (ROOT / "roles/97-topology-exporter/tasks/main.yml").is_file()
    assert (ROOT / "playbook-topology-exporter.yml").is_file()
    unit = (ROOT / "roles/97-topology-exporter/templates/topology-exporter.service.j2").read_text()
    assert "topology_exporter.py" in unit
    assert "TOPOLOGY_EXPORTER_PORT" in unit
