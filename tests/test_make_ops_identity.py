#!/usr/bin/env python3
"""Tests for scripts/fleet/make_ops_identity.py (Phase W4)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "moi", ROOT / "scripts" / "fleet" / "make_ops_identity.py")
moi = importlib.util.module_from_spec(spec)
sys.modules["moi"] = moi
spec.loader.exec_module(moi)

pytest.importorskip("cryptography")


def test_generate_is_idempotent_and_correct(tmp_path):
    assert moi.generate("n1", tmp_path) == "generated"
    assert moi.generate("n1", tmp_path) == "exists"
    nsec = (tmp_path / "n1.nsec").read_text().strip()
    npub = (tmp_path / "n1.npub").read_text().strip()
    assert len(nsec) == 64 and len(npub) == 64
    from cryptography.hazmat.primitives.asymmetric import ec
    derived = ec.derive_private_key(int(nsec, 16), ec.SECP256K1()) \
        .public_key().public_numbers().x.to_bytes(32, "big").hex()
    assert derived == npub
    assert oct((tmp_path / "n1.nsec").stat().st_mode)[-3:] == "600"
