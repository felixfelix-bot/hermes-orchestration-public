#!/usr/bin/env python3
"""Guard: the kdbx migration manifest must be complete before disposal.

PLAN-keepass-retirement, Phase 6. Offline (no age key / no kdbx needed): asserts
the tracked manifest claims every kdbx entry is migrated, and that the
destination sops sets exist. The runtime recomputation is
`scripts/fleet/keepass_inventory.py` + `gen_manifest.py` (needs the age key).
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "state/manager/keepass-migration-manifest.json"
SOPS_DIR = ROOT / "state/sops"
# vault_master is stored as a scalar field, not an `entries` key.
SPECIAL = {"Vault master (secrets.kdbx)"}


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text())


def test_manifest_exists_and_is_valid() -> None:
    m = _manifest()
    assert isinstance(m.get("titles"), dict) and m["titles"]
    assert isinstance(m.get("summary"), dict)


def test_no_missing_titles() -> None:
    s = _manifest()["summary"]
    assert s["missing"] == [], f"unmigrated kdbx titles: {s['missing']}"
    assert s["migrated"] == s["total"]


def test_every_title_is_migrated_or_special() -> None:
    for title, row in _manifest()["titles"].items():
        if title in SPECIAL:
            continue
        assert row["migrated"] is True, f"{title} not migrated"
        assert row["destinations"], f"{title} has no destination"


def test_destination_sops_sets_exist() -> None:
    for name in ("keepass", "nostr", "ssh"):
        p = SOPS_DIR / f"{name}.enc.yaml"
        assert p.is_file(), f"missing authority set {p.name}"
        assert "ENC[AES256_GCM" in p.read_text(), f"{p.name} not encrypted"
