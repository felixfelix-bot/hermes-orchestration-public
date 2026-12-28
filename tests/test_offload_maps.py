#!/usr/bin/env python3
"""O1 (2026-10-09) — offload-map guards.

Widening the offload set reduces the manager's local backlog, but only if the
target boards are (a) listed in the private fleet ledger and (b) secret-clean.
`admin` carries a private key (`t_94b2b240`, caught by the publishability pass)
and MUST stay node-local.

Run: python3 -m pytest tests/test_offload_maps.py -q
"""
from __future__ import annotations

import json
from pathlib import Path

FLEET = Path(__file__).resolve().parent.parent / "state" / "fleet"

EXPECTED_OFFLOAD = {"hermes-orchestration", "router-maintenance",
                    "infrastructure", "multi-tenant"}


def _load(name):
    return json.loads((FLEET / name).read_text())


def test_private_ledger_is_valid_and_contains_widened_boards():
    priv = _load("private_offload_boards.json")
    missing = EXPECTED_OFFLOAD - set(priv)
    assert not missing, f"not in private offload ledger: {missing}"
    for b in EXPECTED_OFFLOAD:
        assert priv[b].get("private") is True
        assert priv[b].get("repo", "").endswith(".git")


def test_secret_bearing_admin_stays_node_local():
    loc = _load("local_only_boards.json")
    boards = set(loc.get("boards") or [])
    assert "admin" in boards, "admin carries a private key; must stay local"
    priv = _load("private_offload_boards.json")
    pub = _load("public_boards.json")
    pubset = set(pub.get("boards") or [])
    assert "admin" not in priv and "admin" not in pubset
