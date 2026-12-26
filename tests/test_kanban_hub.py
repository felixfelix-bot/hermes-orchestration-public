#!/usr/bin/env python3
"""Contract — kanban-git hub is a reachable node (2026-10-13).

Every node's `kanban_git_remote` pointed at `node-b:...hermes-kanban-bare`, which
was off-mesh, so boards never synced and diverged (node-f was missing the
proteomics ralph card t_73360791). The hub moves to node-f: node-f uses the local
bare path; every other node uses the ssh alias to it.

Run: python3 -m pytest tests/test_kanban_hub.py -q
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = (ROOT / "inventory.ini").read_text()
HUB = "/home/fleet/hermes-kanban-bare"


def _line(host: str) -> str:
    for ln in INVENTORY.splitlines():
        parts = ln.split()
        if parts and parts[0] == host and "kanban_git_remote=" in ln:
            return ln
    raise AssertionError(f"no inventory kanban_git_remote line for {host}")


def test_node-f_is_the_local_hub():
    m = re.search(r"kanban_git_remote=(\S+)", _line("node-f"))
    assert m and m.group(1) == HUB, f"node-f must be the local hub, got {m and m.group(1)}"


def test_other_nodes_point_at_node-f_hub():
    for host in ("node-a", "node-e", "node-g", "node-b"):
        m = re.search(r"kanban_git_remote=(\S+)", _line(host))
        assert m and m.group(1) == f"node-f:{HUB}", f"{host} hub not node-f: {m and m.group(1)}"


def test_no_node-b_hub_remains():
    assert "node-b:/home/fleet/hermes-kanban-bare" not in INVENTORY
