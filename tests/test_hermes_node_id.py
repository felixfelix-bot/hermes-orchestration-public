#!/usr/bin/env python3
"""Tests for scripts/fleet/hermes_node_id.py — the FIPS node_addr derivation."""
from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"

spec = importlib.util.spec_from_file_location("hermes_node_id", FLEET / "hermes_node_id.py")
hni = importlib.util.module_from_spec(spec)
sys.modules["hermes_node_id"] = hni
spec.loader.exec_module(hni)


def test_node_id_is_sha256_first_16_bytes():
    xonly = bytes(range(32))
    assert hni.node_id_from_xonly(xonly) == hashlib.sha256(xonly).hexdigest()[:32]
    assert len(hni.node_id_from_xonly(xonly)) == 32


def test_node_id_rejects_wrong_length():
    import pytest
    with pytest.raises(ValueError):
        hni.node_id_from_xonly(b"\x00" * 31)


def test_bech32_roundtrip_of_known_npub():
    # node-a's ops npub (from ~/.hermes/keys/hermes-ops/node-a.npub).
    npub = "npub1redacted"
    hrp, payload = hni.bech32_decode(npub)
    assert hrp == "npub" and len(payload) == 32
    # derivation is deterministic and equals the sha256 rule
    assert hni.node_id_from_npub(npub) == hashlib.sha256(payload).hexdigest()[:32]


def test_bad_checksum_rejected():
    import pytest
    with pytest.raises(ValueError):
        hni.bech32_decode("npub1redacted")
