#!/usr/bin/env python3
"""Authority map for the paths that caused the 2026-10-07 revert hazard.

The disk-full fix was committed into a live directory that the manifest already
declares authority=repo, so converge reverted it. Pin the authority of the
affected live paths so a future edit cannot silently flip them.
"""
from __future__ import annotations

import fnmatch
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import managed_manifest as mm  # noqa: E402

MANIFEST = ROOT / "state" / "fleet" / "managed_files.json"
MAN = json.loads(MANIFEST.read_text())
RULES = {r["id"]: r for r in MAN.get("rules", [])}


def test_manifest_is_valid():
    assert mm.validate(MAN) == []


def test_deploy_targets_are_repo_authority():
    # scripts/fleet and systemd are role-deployed: live MUST equal the repo.
    assert RULES["fleet-scripts"]["authority"] == "repo"
    assert RULES["fleet-scripts"]["live_dir"] == "~/.hermes/scripts"
    assert RULES["systemd-units"]["authority"] == "repo"


def test_node_authored_scripts_are_live_authority():
    # manager scripts are authored on the node and synced into the repo.
    assert RULES["manager-scripts"]["authority"] == "live"
    assert RULES["manager-scripts"]["live_dir"] == "~/.hermes/profiles/manager/scripts"


def test_repo_authority_live_dirs_are_known():
    # The set the live-dir gate audits; a new authority=repo dir is fine but
    # must be intentional (this assertion is the review chokepoint).
    dirs = {d["id"] for d in mm.load_managed_dirs(MAN)}
    assert {"fleet-scripts", "systemd-units"} <= dirs


def _rules_for(rel: str) -> list[dict]:
    out = []
    for rule in MAN.get("rules", []):
        if rule.get("kind", "dir") != "dir":
            continue
        base = rule["repo_dir"].rstrip("/") + "/"
        if not rel.startswith(base):
            continue
        sub = rel[len(base):]
        if "/" in sub and not rule.get("recurse"):
            continue
        if any(fnmatch.fnmatch(sub, g) for g in rule.get("include") or ["*"]):
            out.append(rule)
    return out


def test_rendered_live_has_one_repo_authority_and_a_writer():
    # A rendered_live path is still config-as-code: exactly one rule maps it and
    # that rule must be authority=repo, and a writer must be declared. Two rules
    # (or an authority=live twin) would make the live path's owner ambiguous.
    rl = MAN["rendered_live"]
    assert set(rl["paths"]) == set(rl["writers"])
    for rel in rl["paths"]:
        rules = _rules_for(rel)
        assert len(rules) == 1, (rel, [r["id"] for r in rules])
        assert rules[0]["authority"] == "repo", rel
        assert str(rl["writers"][rel]).strip(), rel


def test_gateway_unit_is_rendered_live():
    # The gateway runtime rewrites its own unit (absolute paths, ExecStop hooks),
    # so byte-equality can never hold; it must be a declared render, not drift.
    rl = MAN["rendered_live"]
    assert "systemd/hermes-gateway.service" in rl["paths"]
    assert rl["writers"]["systemd/hermes-gateway.service"].strip()
