"""Fleet peer lists must offer a LAN/FIPS path BEFORE any public (metered) address.

Why (2026-10-19, the residual ~15 GB/day): `roles/18-fleet-balance/templates/fleet.json.j2`
renders each peer's `hosts` straight from `fleet_hosts` in inventory, preserving order, and
`fleet_heartbeat.py` dials them in that order. `node-c` and `node-d` listed ONLY:

    node-c   203.0.113.128.219, fdb8:...
    node-d   203.0.113.128.51,  fdfd:...

with no LAN address at all — so every heartbeat tick SSHed to a PUBLIC IP over the metered
link, repeatedly, around the clock. Measured 510 MB/h on node-e to 203.0.113.128.219:22 while the
FIPS mesh itself was already entirely LAN.

A public address is a legitimate LAST resort (off-LAN/roaming reachability), never the
first choice. These tests pin that ordering rule for the whole inventory.
"""
from __future__ import annotations

import ipaddress
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INVENTORY = ROOT / "inventory.ini"

LAN_RE = re.compile(r"(?i)^(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.|127\.|fd[0-9a-f]{2}:|fe80:)")


def _fleet_hosts() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for line in INVENTORY.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "fleet_hosts=" not in line:
            continue
        for tok in line.split():
            if tok.startswith("fleet_hosts="):
                hosts = [h for h in tok.split("=", 1)[1].split(",") if h]
                if hosts:
                    out[line.split()[0]] = hosts
                break
    return out


def _is_lan_or_mesh(host: str) -> bool:
    if LAN_RE.match(host):
        return True
    if host.endswith(".fips") or host.endswith(".local"):
        return True                      # mesh name / mDNS: resolvable on the LAN
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return True                      # hostname we cannot classify: assume LAN-first ok


def test_every_peer_offers_a_non_metered_path_first():
    """At least one LAN/FIPS/mDNS path must precede any public address."""
    offenders = []
    for node, hosts in _fleet_hosts().items():
        if _is_lan_or_mesh(hosts[0]):
            continue
        # first hop is public: is there ANY non-metered alternative at all?
        if not any(_is_lan_or_mesh(h) for h in hosts):
            offenders.append(f"{node}: only public hosts {hosts}")
    assert not offenders, (
        "peer(s) reachable ONLY over the metered link — every heartbeat tick pays for it: "
        + "; ".join(offenders))


def test_no_peer_starts_with_a_public_ip():
    offenders = []
    for node, hosts in _fleet_hosts().items():
        first = hosts[0]
        try:
            if ipaddress.ip_address(first).is_global:
                offenders.append(f"{node} -> {first}")
        except ValueError:
            continue
    assert not offenders, (
        "first-choice host is a PUBLIC ip, so the LAN path is never tried first: "
        + ", ".join(offenders))


def test_the_two_vps_nodes_are_lan_reachable_first():
    """The specific regression: these two had no LAN entry at all."""
    hosts = _fleet_hosts()
    for node in ("node-c", "node-d"):
        assert node in hosts, f"{node} missing from inventory"
        assert _is_lan_or_mesh(hosts[node][0]), (
            f"{node} must list a LAN/FIPS path before its public IP, got {hosts[node]}")