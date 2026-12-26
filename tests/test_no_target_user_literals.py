#!/usr/bin/env python3
"""Guard (Phase Q0): node roles must resolve the TARGET user/home, not the
controller's `fleet`. New fleet nodes use `fleet`, so a hardcoded
controller user silently configures the wrong home.

Scans role YAML/Jinja for `fleet` on non-comment lines. Controller-only
sources (identified by `repo_dir`, which is the Ansible copy SOURCE) are exempt.
"""
from __future__ import annotations

from pathlib import Path

ROLES = Path(__file__).resolve().parent.parent / "roles"


def _offending():
    hits = []
    for f in ROLES.rglob("*"):
        if f.suffix not in (".yml", ".yaml", ".j2"):
            continue
        for i, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
            code = line.split("#", 1)[0]      # ignore inline comments
            if "fleet" not in code:
                continue
            if "repo_dir" in code:            # controller-side copy source — exempt
                continue
            hits.append(f"{f.relative_to(ROLES)}:{i}: {line.strip()}")
    return hits


def test_no_target_user_literals_in_roles():
    hits = _offending()
    assert not hits, "hardcoded target user fleet:\n" + "\n".join(hits)


def test_routstrd_lane_uses_target_home():
    txt = (ROLES / "51-routstrd-lane/defaults/main.yml").read_text()
    assert "/home/fleet" not in txt
    assert "ansible_user_dir" in txt


def test_bandwidth_meter_uses_target_user():
    txt = (ROLES / "56-bandwidth-meter/defaults/main.yml").read_text()
    assert "syncthing@fleet" not in txt
    assert "syncthing@{{ ansible_user_id }}" in txt


def test_fleet_balance_has_no_controller_default():
    txt = (ROLES / "18-fleet-balance/templates/fleet.json.j2").read_text()
    assert "default('fleet')" not in txt
