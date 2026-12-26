#!/usr/bin/env python3
"""Contract tests for the node-pressure hardening (D-166, config-as-code).

The 2026-09-27 node-b audit found load 166/255/158 on 4 cores with fixes applied
by hand over ssh. These tests pin the DECLARATIVE sources so the same fixes are
reproducible from `ansible-playbook -i inventory.ini playbook-node.yml` and a
converge cannot silently drop one.

Nothing here touches a host — every assertion reads a repo file.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _inventory_host(host: str) -> dict[str, str]:
    """Parse one host's key=value pairs out of inventory.ini (INI-ish, not strict).

    A host appears more than once (a bare `node-b` in [workers], the
    fully-declared line in [fleet]), so every matching line is merged.
    """
    out: dict[str, str] = {}
    found = False
    for line in (ROOT / "inventory.ini").read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "[")):
            continue
        parts = line.split()
        if parts and parts[0] == host:
            found = True
            for kv in parts[1:]:
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    out[k] = v
    if not found:
        raise AssertionError(f"host {host!r} not found in inventory.ini")
    return out


def _text(rel: str) -> str:
    p = ROOT / rel
    assert p.exists(), f"missing {rel}"
    return p.read_text()


# ── inventory: the per-node declaration is the single source of truth ────────

def test_node-b_fleet_cap_is_declared():
    """A 4-core node must not admit 4 concurrent heavy workers."""
    assert _inventory_host("node-b")["hermes_fleet_cap"] == "3"


def test_node-b_declared_swappiness_matches_its_zram_host_reality():
    """10 was declared but inert (zramswap asserted 180); 100 is the zram value."""
    assert _inventory_host("node-b")["node_reclaim_swappiness"] == "100"


def test_node-b_parks_the_crash_looping_exit_containers():
    stopped = _inventory_host("node-b")["node_reclaim_stop_containers"]
    for c in ("fips-exit-dispatch-1", "fips-exit-exit-clearnet-1"):
        assert c in stopped, f"{c} must be declared in node_reclaim_stop_containers"


# ── role 59: gateway/proxy pressure env is role-owned, not hand-edited ───────

def test_dispatch_health_owns_gateway_pressure_dropin():
    t = _text("roles/59-dispatch-health/tasks/main.yml")
    assert "HERMES_FLEET_CAP" in t
    assert "OOMScoreAdjust=-500" in t
    assert "hermes-gateway.service.d" in t


def test_dispatch_health_protects_the_inference_proxy_from_oom():
    t = _text("roles/59-dispatch-health/tasks/main.yml")
    assert "zai-proxy.service.d" in t


# ── role 62: one dispatcher per node, deprecated/looping units masked ───────

def test_unit_hygiene_role_exists_and_is_wired_into_the_node_playbook():
    assert (ROOT / "roles/62-unit-hygiene/tasks/main.yml").exists()
    play = yaml.safe_load(_text("playbook-node.yml"))
    names = []
    for entry in play[0]["roles"]:
        names.append(entry if isinstance(entry, str) else entry.get("role"))
    assert "62-unit-hygiene" in names


def test_unit_hygiene_masks_the_duplicate_dispatchers_and_the_dead_gateway():
    t = _text("roles/62-unit-hygiene/defaults/main.yml")
    for unit in ("warm-gateway.service",
                 "hermes-worker.service",
                 "hermes-dispatch-node-b.service"):
        assert unit in t, f"{unit} must be masked by 62-unit-hygiene"


# ── role 60: the declared swappiness must actually stick against zramswap ────

def test_node_reclaim_aligns_zramswap_swappiness():
    t = _text("roles/60-node-reclaim/tasks/main.yml")
    assert "/etc/default/zramswap" in t
    assert "SWAPPINESS" in t


def test_node_reclaim_reasserts_swappiness_after_zramswap_starts():
    """zramswap re-asserts 180 at boot, so the declared value needs a post-hook.

    A live `systemctl restart zramswap` is NOT the fix: swapoff would pull every
    page back into RAM (an OOM risk on a 10 GB node), so the drop-in runs
    `sysctl -w` *after* the unit starts instead.
    """
    t = _text("roles/60-node-reclaim/tasks/main.yml")
    assert "zramswap.service.d" in t
    assert "ExecStartPost" in t


# ── role 26: ngit-CI cache-save must not tar the module cache per job ────────

def test_dispatch_balance_disables_the_act_cache_save():
    t = _text("roles/26-dispatch-balance/tasks/ngit_ci_deploy.yml")
    assert "NGIT_CI_ACT_CACHE_ENABLED" in t
    assert "false" in t


def test_ngit_ci_deploy_role_is_included_from_main():
    assert "ngit_ci_deploy.yml" in _text("roles/26-dispatch-balance/tasks/main.yml")


# ── the decision record ─────────────────────────────────────────────────────

def test_decision_record_exists():
    assert "D-166" in _text("DECISIONS.md")


# ── every touched ansible file must actually PARSE (a task `name:` with an
#    unquoted ": " silently broke role 62 once — pytest substring checks and
#    `--syntax-check` both missed it, a real converge did not) ────────────────

def test_every_role_task_file_parses_as_yaml():
    bad = []
    for f in sorted((ROOT / "roles").glob("*/tasks/*.yml")):
        try:
            yaml.safe_load(f.read_text())
        except yaml.YAMLError as exc:
            bad.append(f"{f.relative_to(ROOT)}: {exc}")
    assert not bad, "unparseable role task files:\n" + "\n".join(bad)


def test_playbooks_parse_as_yaml():
    bad = []
    for f in sorted(ROOT.glob("playbook*.yml")):
        try:
            yaml.safe_load(f.read_text())
        except yaml.YAMLError as exc:
            bad.append(f"{f.name}: {exc}")
    assert not bad, "unparseable playbooks:\n" + "\n".join(bad)
