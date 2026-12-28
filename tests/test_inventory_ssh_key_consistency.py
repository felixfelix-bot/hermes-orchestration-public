"""Inventory SSH-key consistency.

`fleet_ssh_key` and `ansible_ssh_private_key_file` are two names for the same
thing: the key used to reach a host. When they disagree, the inventory asserts a
credential that does not work, and the failure surfaces far away from the cause.

Measured 2026-12-09: `node-e` and `node-f` declared
`fleet_ssh_key=~/.ssh/id_ed25519` while `ansible_ssh_private_key_file=~/.ssh/id_fleet`.
`id_ed25519` is NOT in node-f's authorized_keys; `id_fleet` is. The practical
consequence was that node-e read as "unreachable, state unknown" in the security
audit — a node written off as unmeasurable because its inventory line pointed at
a key that cannot open it. An unmeasured node is not a clean node.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
INVENTORY = REPO / "inventory.ini"


def _fleet_hosts() -> dict[str, dict[str, str]]:
    """Parse `key=value` pairs for every inventory line that has a fleet_node."""
    hosts: dict[str, dict[str, str]] = {}
    for raw in INVENTORY.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "[")):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        pairs: dict[str, str] = {}
        for token in parts[1:]:
            if "=" in token:
                k, _, v = token.partition("=")
                pairs[k] = v.strip('"')
        if "fleet_node" not in pairs:
            continue
        # `ansible_connection=local` hosts are inventory-only: no SSH path
        # exists, so a key assertion about them is meaningless.
        if pairs.get("ansible_connection") == "local":
            continue
        hosts[parts[0]] = pairs
    return hosts


def test_no_host_declares_two_different_ssh_keys():
    offenders = []
    for host, pairs in _fleet_hosts().items():
        conn = pairs.get("ansible_ssh_private_key_file")
        fleet = pairs.get("fleet_ssh_key")
        if conn and fleet and conn != fleet:
            offenders.append(f"{host}: ansible_ssh_private_key_file={conn} fleet_ssh_key={fleet}")
    assert not offenders, (
        "inventory declares two different SSH keys for the same host — one of "
        "them does not work:\n  " + "\n  ".join(offenders)
    )


def test_every_fleet_host_declares_a_key():
    missing = [h for h, p in _fleet_hosts().items() if not p.get("fleet_ssh_key")]
    assert not missing, f"fleet hosts without fleet_ssh_key: {missing}"


def test_the_declared_key_actually_exists_locally():
    """A path typo is indistinguishable from an unreachable node."""
    missing = []
    for host, pairs in _fleet_hosts().items():
        key = pairs.get("fleet_ssh_key")
        if not key:
            continue
        path = Path(key.replace("~", str(Path.home())))
        if not path.exists():
            missing.append(f"{host}: {key}")
    assert not missing, f"fleet_ssh_key points at a file that does not exist: {missing}"