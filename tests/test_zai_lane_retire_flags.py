#!/usr/bin/env python3
"""t_72683a93 — retired z.ai lane flags are repo-declared state (role 29).

The `friend` lane was retired by operator decision 2026-09-21
(docs/PLAN-retire-zai-friend-key-2026-09-21.md) and its credential deleted
2026-09-26 (Phase M). Phase M removed the loader, but the card's belt-and-braces
ask is an EXPLICIT manual retire — `~/.hermes/bot/.key_disabled_friend` WITH an
operator `.meta` sidecar so the self-healing auto-clear never removes it.

Per the operator IaC standing rule (2026-09-27) such a flag must be
version-controlled state materialized by a role, never a hand touch, so a
rebuilt node carries the operator intent and a deploy rolls it back cleanly.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ROLE = ROOT / "roles" / "29-live-router"
TASKS = ROLE / "tasks" / "main.yml"
DEFAULTS = ROLE / "defaults" / "main.yml"


def _tasks() -> list[dict]:
    return [t for t in yaml.safe_load(TASKS.read_text()) if isinstance(t, dict)]


def _defaults() -> dict:
    return yaml.safe_load(DEFAULTS.read_text())


def test_defaults_declare_retired_lanes_map():
    d = _defaults()
    assert isinstance(d.get("router_retired_lanes"), dict), (
        "role 29 must declare a router_retired_lanes config map"
    )


def test_friend_lane_retired_with_operator_reason():
    rl = _defaults()["router_retired_lanes"]
    assert "friend" in rl, "the retired z.ai 'friend' lane must be declared"
    reason = rl["friend"].get("reason", "")
    assert "2026-09-21" in reason, "reason must cite the operator decision date"
    assert "NEVER auto-clear" in reason.replace("never auto-clear", "NEVER auto-clear") or \
           "never auto-clear" in reason.lower(), \
        "reason must forbid self-healing auto-clear"


def _module_args(t: dict) -> dict:
    """Return the module-args dict of an ansible task (the non-reserved key)."""
    reserved = {"name", "when", "loop", "loop_control", "notify", "tags",
                "register", "changed_when", "failed_when", "become",
                "delegate_to", "run_once", "check_mode", "vars", "rescue",
                "always", "block", "listen", "ignore_errors", "no_log",
                "until", "retries", "delay", "environment"}
    for k, v in t.items():
        if k not in reserved and isinstance(v, dict):
            return v
    return {}


def test_role_materializes_flag_and_sidecar():
    flag_tasks = [t for t in _tasks()
                  if ".key_disabled_" in str(_module_args(t).get("dest", ""))]
    assert len(flag_tasks) >= 2, (
        "role 29 must materialize both the .key_disabled_<lane> flag and the "
        ".key_disabled_<lane>.meta sidecar from router_retired_lanes"
    )
    dests = [str(_module_args(t).get("dest", "")) for t in flag_tasks]
    assert any(d.endswith(".meta") for d in dests), "sidecar .meta must be materialized"
    assert any(not d.endswith(".meta") for d in dests), "flag file must be materialized"
    for t in flag_tasks:
        assert "router_retired_lanes" in str(t.get("loop", "")), (
            "flags must be looped from the config map, not hardcoded per lane"
        )


def test_flag_tasks_do_not_restart_proxy():
    # Disable flags are read per-request at runtime (_is_manually_disabled
    # stats the filesystem); a flag change must not bounce the live proxy.
    for t in _tasks():
        dest = str(_module_args(t).get("dest", ""))
        if ".key_disabled_" in dest:
            assert not t.get("notify"), (
                f"flag task '{t.get('name')}' must not notify a reload/restart"
            )


def test_sidecar_marks_operator_placement():
    # The .meta must carry placed_by=operator so the auto-clear logic
    # (_read_disable_meta) refuses to touch it (proxy P1 policy).
    for t in _tasks():
        dest = str(_module_args(t).get("dest", ""))
        if dest.endswith(".meta"):
            content = str(_module_args(t).get("content", ""))
            assert "operator" in content, (
                "sidecar content must set placed_by=operator"
            )


def test_live_tree_matches_repo_when_deployed():
    # Guard for the deployed node: if the live flag exists it must match the
    # repo-declared lane set (skip silently on nodes where it is not deployed).
    live = Path.home() / ".hermes" / "bot" / ".key_disabled_friend"
    if not live.exists():
        return
    meta = Path(str(live) + ".meta")
    assert meta.exists(), "live friend flag must carry its .meta sidecar"
    import json
    data = json.loads(meta.read_text())
    assert data.get("placed_by") == "operator"
    assert data.get("expiry") is None
