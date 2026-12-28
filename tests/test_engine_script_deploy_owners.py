"""Deploy-ownership contract for the engine scripts (t_ctx_governor_ansible).

Fleet rule (AGENTS.md / ADR-005, D-134/D-141): every file in ~/.hermes/bot must
be installed by a ROLE — never by hand, never by hoping a glob picks it up.

The manager context-length governor (scripts/engine/dynamic_context_length_governor.py)
is the module that pins the manager profile's context_length and heals drift. It
was tracked in git but listed in NO role's explicit deploy list, and the live copy
had drifted from origin/master (the 256k pin existed only on a local branch) — a
rebuilt node would silently have run the 1M governor.

These tests fail closed if the governor loses its deploy owner, or if the two
owners (role 29 router_engine_files vs role 23's engine-script glob) are allowed
to disagree again.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml
import pytest

ROOT = Path(__file__).resolve().parents[1]
GOVERNOR = "dynamic_context_length_governor.py"


def _role29_engine_files() -> list[str]:
    defaults = yaml.safe_load((ROOT / "roles/29-live-router/defaults/main.yml").read_text())
    return list(defaults.get("router_engine_files") or [])


def _role23_excludes() -> list[str]:
    doc = yaml.safe_load((ROOT / "roles/23-state-sync/tasks/main.yml").read_text())
    excludes: list[str] = []
    for task in doc or []:
        find = (task or {}).get("ansible.builtin.find") or (task or {}).get("find")
        if isinstance(find, dict) and "excludes" in find:
            excludes += list(find["excludes"] or [])
    return excludes


def _engine_top_rule() -> dict:
    manifest = json.loads((ROOT / "state/fleet/managed_files.json").read_text())
    for rule in manifest.get("rules", []):
        if rule.get("id") == "engine-top":
            return rule
    raise AssertionError("engine-top rule missing from managed_files.json")


def test_governor_script_exists():
    f = ROOT / "scripts/engine" / GOVERNOR
    assert f.is_file(), f"{GOVERNOR} must live in scripts/engine/"
    assert f.stat().st_size > 0


def test_governor_has_an_explicit_deploy_owner():
    """It must be in role 29's explicit list — the manifest's declared owner."""
    assert GOVERNOR in _role29_engine_files(), (
        f"{GOVERNOR} is in no role's explicit deploy list. A rebuilt manager node "
        "would not install it (the D-141 drift pattern)."
    )


def test_role23_glob_does_not_also_own_the_governor():
    """Role 29 owns it; role 23's catch-all glob must exclude it (D-134)."""
    assert GOVERNOR in _role23_excludes(), (
        f"{GOVERNOR} must be listed in role 23's find excludes so a single role "
        "owns it and no stale copy can clobber it."
    )


def test_manifest_owner_matches_the_role_that_lists_it():
    rule = _engine_top_rule()
    assert rule.get("owner_role") == "29-live-router"
    assert rule.get("repo_dir") == "scripts/engine"
    assert rule.get("live_dir") == "~/.hermes/bot"


def test_committed_governor_pins_the_manager_at_1m():
    """The version-controlled copy must carry the WS4 1M pin.

    The 2026-10-03 256k pin made compression fire early, but the auxiliary
    summarizer was itself 256k and the lane failed. The 2026-10-24 WS4 fix
    pins the summarizer to 1M and requires the manager context to stay at 1M.
    """
    src = (ROOT / "scripts/engine" / GOVERNOR).read_text()
    assert '"manager": 1_048_576' in src, (
        "committed governor must pin the manager profile to 1_048_576 (1M)"
    )
    assert '"manager": 262_144' not in src


def test_every_role29_engine_file_exists_in_repo():
    missing = []
    for fname in _role29_engine_files():
        if not (ROOT / "scripts/engine" / fname).is_file():
            missing.append(fname)
    assert missing == [], (
        "role 29 router_engine_files lists paths missing from scripts/engine/: "
        + ", ".join(missing))
