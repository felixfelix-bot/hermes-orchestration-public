"""Tests for the FIPS mesh-address derivation used to scope mesh ingress rules.

AUDIT 2026-12-04 (C2/H3): /etc/fips/fips.d/40-router.nft used to be two UNscoped
lines, exposing the LLM router (:9099, no inbound auth) and the placement
coordinator (:9110, unauth POST /v1/promote) to every mesh peer. Role
17-root-active now renders `ip6 saddr <peer>/128` rules, deriving each peer's
tunnel address from its npub.

These tests pin the derivation to values MEASURED on the live fleet, because a
wrong derivation is worse than no rule: it either blocks legitimate followers or
(the classic failure) silently matches nothing and looks like it works.

Source of truth: `fipsctl`/`ip -6 addr show fips0` on node-b and node-a,
2026-12-04. The rule is b"\xfd" + SHA-256(x-only pubkey)[:15] — which is NOT the
same bytes as `node_addr` (= SHA-256(pk)[:16], no fd prefix).
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

# Repo convention (see tests/test_headroom_disk.py): load the script by path —
# `scripts/fleet/` is not a package, so a plain import does not resolve.
ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "hermes_node_id", ROOT / "scripts" / "fleet" / "hermes_node_id.py"
)
hermes_node_id = importlib.util.module_from_spec(_spec)
sys.modules["hermes_node_id"] = hermes_node_id
_spec.loader.exec_module(hermes_node_id)

mesh_cidr_from_npub = hermes_node_id.mesh_cidr_from_npub
node_id_from_npub = hermes_node_id.node_id_from_npub

# npub -> tunnel address, both read off the live nodes.
LIVE = {
    "npub1redacted": "fd00:db8::1",
    "npub1redacted": "fd00:db8::1",
}


@pytest.mark.parametrize("npub,expected", sorted(LIVE.items()))
def test_mesh_cidr_matches_live_fleet_address(npub, expected):
    assert mesh_cidr_from_npub(npub) == f"{expected}/128"


def test_mesh_cidr_is_not_the_node_addr_with_fd_prefix():
    """Regression guard: the intuitive-but-wrong derivation must FAIL.

    `b"\\xfd" + sha256(pk)[:15]` != `b"\\xfd" + node_addr[1:]`. Swapping them
    yields a well-formed fd00::/8 address that matches no real peer, so the
    rule silently never fires.
    """
    npub, expected = next(iter(LIVE.items()))
    wrong = f"fd{node_id_from_npub(npub)[2:]}/128"
    assert mesh_cidr_from_npub(npub) != wrong
    assert mesh_cidr_from_npub(npub) == f"{expected}/128"


def test_every_roster_node_derives_a_single_host_cidr():
    """A roster entry that cannot be derived is a fail-closed condition."""
    roster = json.loads((ROOT / "state" / "fleet" / "nodes.json").read_text())
    nodes = [n for n in roster["nodes"] if n.get("fips_npub")]
    assert nodes, "roster has no npubs — the allowlist assert would fail closed"
    for node in nodes:
        cidr = mesh_cidr_from_npub(node["fips_npub"])
        assert cidr.endswith("/128"), cidr
        assert cidr.startswith("fd"), cidr


def test_bad_npub_is_skipped_not_silently_widened():
    """The --cidrs CLI path must return non-zero when NOTHING derives."""
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "fleet" / "hermes_node_id.py"),
         "--cidrs", "npub1notarealnpub,alsobad"],
        capture_output=True, text=True,
    )
    assert out.returncode == 1, out.stdout
    assert out.stdout.strip() == ""
    assert "skip" in out.stderr


def test_cidrs_cli_prints_one_line_per_valid_npub():
    out = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "fleet" / "hermes_node_id.py"),
         "--cidrs", ",".join(LIVE)],
        capture_output=True, text=True,
    )
    assert out.returncode == 0, out.stderr
    lines = out.stdout.strip().splitlines()
    assert lines == [f"{v}/128" for v in LIVE.values()]
