#!/usr/bin/env python3
"""Offline guards for the local secret authority (PLAN-secret-authority-local, A).

These tests never contact OpenBao and never decrypt secrets. They pin two
things:

  * structural coverage — every runtime ``secret/fleet/*`` path has a
    git-tracked sops ciphertext backing (so a path cannot be added without its
    durable local authority);
  * the JSON-string normalization used by the export tool, so KV-v2's untyped
    string storage round-trips to the structured sops form.

The runtime cross-check is ``scripts/fleet/openbao_export_to_sops.py --check``.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOPS_DIR = ROOT / "state" / "sops"

# Authority secret sets. Runtime sets mirror `secret/fleet/*`; `logins` is
# authority-only (login/root passwords applied by role 74, never in OpenBao).
# Add new paths here; `openbao_export_to_sops.py --check` is the runtime check.
FLEET_SECRET_PATHS = [
    "env-master",
    "keepass",
    "nostr",
    "providers",
    "wifi-profiles",
    "logins",
]


def _load_export():
    path = ROOT / "scripts" / "fleet" / "openbao_export_to_sops.py"
    spec = importlib.util.spec_from_file_location("openbao_export_to_sops", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["openbao_export_to_sops"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("name", FLEET_SECRET_PATHS)
def test_authority_sops_backing_present(name: str) -> None:
    dest = SOPS_DIR / f"{name}.enc.yaml"
    assert dest.is_file(), f"missing sops backing for secret/fleet/{name}"
    assert dest.stat().st_size > 0


@pytest.mark.parametrize("name", FLEET_SECRET_PATHS)
def test_authority_backing_is_encrypted(name: str) -> None:
    text = (SOPS_DIR / f"{name}.enc.yaml").read_text()
    assert "ENC[AES256_GCM" in text, f"{name} does not look age/sops encrypted"
    assert "age:" in text, f"{name} lacks an age recipient"


def test_decode_json_string_list_to_list() -> None:
    mod = _load_export()
    assert mod._decode('["a", "b"]') == ["a", "b"]


def test_decode_json_string_dict_to_dict() -> None:
    mod = _load_export()
    assert mod._decode('{"profiles": [1, 2]}') == {"profiles": [1, 2]}


def test_decode_leaves_scalars_and_tokens_alone() -> None:
    mod = _load_export()
    assert mod._decode("plain-secret") == "plain-secret"
    assert mod._decode("12345") == "12345"
    assert mod._decode("[not json") == "[not json"
    assert mod._decode("") == ""


def test_normalize_applies_decode_per_field() -> None:
    mod = _load_export()
    assert mod.normalize({"profiles": "[1, 2]", "token": "abc"}) == {
        "profiles": [1, 2],
        "token": "abc",
    }
