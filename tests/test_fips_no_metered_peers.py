"""Fleet mesh config must never hand a peer a METERED address when it is LAN-reachable.

Why (2026-10-19, the 60 GB/day investigation): `state/fleet/nodes.json` is the IaC source
for every node's `/etc/fips/fips.yaml` (role 03-fips-mesh). Two nodes carried
`fips_addr` pointing at their PUBLIC VPS IPs —
  node-c   203.0.113.128.219:2121
  node-d   203.0.113.128.51:2121
— while being reachable on the LAN at 192.0.2.2.30 / .25 like every other node. Every peer
therefore established a UDP:2121 link over the INTERNET to those two, and the mesh's
continuous MMP/heartbeat chatter ran on a metered link: ~180 MB/h at one measurement,
≈4.7 GB/day, on top of the earlier kanban-sync burn.

The correct shape is what the other five nodes already have: no `fips_addr`, so the peer is
reached via LAN rendezvous. A public address is only legitimate for a genuinely off-LAN
node — and that must be an explicit, deliberate field, not a leftover.
"""
from __future__ import annotations

import ipaddress
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NODES = ROOT / "state" / "fleet" / "nodes.json"


def _nodes() -> list[dict]:
    return json.loads(NODES.read_text())["nodes"]


def test_lan_reachable_peers_never_carry_a_public_fips_addr():
    """A global (metered) address on a LAN-reachable node bills mesh chatter to the WAN.

    A deliberately off-LAN node DOES legitimately need one public seed to bootstrap, so
    that case must opt in explicitly via `public_seed: true` rather than being silently
    allowed (or silently banned, which would break roaming nodes).
    """
    offenders = []
    for n in _nodes():
        addr = (n.get("fips_addr") or "").strip()
        if not addr or n.get("public_seed") is True:
            continue                     # explicit off-LAN seed: allowed by design
        host = addr.rsplit(":", 1)[0]
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            continue                     # hostname: cannot prove metered here
        if ip.is_global:
            offenders.append(f"{n.get('id')}={addr}")
    assert not offenders, (
        "LAN-reachable node(s) pinned to PUBLIC mesh addresses (metered traffic): "
        + ", ".join(offenders) + " — set public_seed: true only for a genuinely off-LAN node")


def test_lan_reachable_nodes_use_rendezvous_not_static_addresses():
    """The two nodes that burned had LAN presence yet static public peers."""
    for n in _nodes():
        if n.get("id") in ("node-c", "node-d"):
            assert not n.get("fips_addr"), (
                f"{n['id']} is LAN-reachable and must not pin a static fips_addr")


def test_public_ip_is_retained_for_ops_but_not_used_as_a_mesh_address():
    """public_ip stays as documentation/SSH context; it must not leak into fips_addr."""
    by_id = {n.get("id"): n for n in _nodes()}
    for nid in ("node-c", "node-d"):
        n = by_id.get(nid, {})
        assert n.get("public_ip"), f"{nid} lost its public_ip record (ops still needs it)"
        # stronger: no static mesh address at all for a LAN-reachable node
        assert not n.get("fips_addr"), (
            f"{nid} still carries a static fips_addr ({n.get('fips_addr')})")