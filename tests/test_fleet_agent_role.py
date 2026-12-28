#!/usr/bin/env python3
"""Contract tests for roles/92-fleet-agent (P2, fleet nostr control plane).

Option A (P1, manager 2026-10-13): the relay — and therefore this agent —
rides the node's EXISTING FIPS mesh and the node's EXISTING fleet key. There is
NO second netns, so "run inside the FIPS netns" is just "run on the node", as a
native systemd USER unit (it needs the login user's fleet key).

These tests pin the invariants a future edit must not silently break:
  * the two events are addressable kind-30078 (`fleet/status/<node>` +
    `fleet/heartbeat/<node>`) and the readback proves the relay STORED one,
  * collection is REUSED (ExecStartPre runs the canonical collector), never
    rebuilt inside the agent,
  * fail-closed OS assert (no `when`, which would make it SKIP not fail),
  * nak is required before the publisher is enabled,
  * no secret ever reaches the repo (the nsec stays on the node),
  * the role stays idempotent (no `state: latest`).
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "92-fleet-agent"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS_YAML = yaml.safe_load((ROLE / "tasks" / "main.yml").read_text())
TASKS_TEXT = (ROLE / "tasks" / "main.yml").read_text()
HANDLERS_TEXT = (ROLE / "handlers" / "main.yml").read_text()
SERVICE = (ROLE / "templates" / "fleet-agent.service.j2").read_text()
TIMER = (ROLE / "templates" / "fleet-agent.timer.j2").read_text()
PLAYBOOK = (ROOT / "playbook-fleet-agent.yml").read_text()
README = (ROLE / "README.md").read_text()


def all_tasks():
    out = []

    def walk(items):
        for item in items or []:
            if isinstance(item, dict):
                out.append(item)
                walk(item.get("block"))
                walk(item.get("rescue"))
                walk(item.get("always"))

    walk(TASKS_YAML)
    return out


def task(fragment):
    for item in all_tasks():
        if fragment.lower() in (item.get("name") or "").lower():
            return item
    raise AssertionError(f"missing task {fragment!r}")


def _cmd_of(t):
    for mod in ("ansible.builtin.shell", "ansible.builtin.command"):
        v = t.get(mod)
        if isinstance(v, dict):
            return v.get("cmd") or ""
        if isinstance(v, str):
            return v
    return ""


# --------------------------------------------------------------------------- #
# layout + wiring
# --------------------------------------------------------------------------- #
def test_role_layout():
    for rel in (
        "defaults/main.yml",
        "tasks/main.yml",
        "handlers/main.yml",
        "templates/fleet-agent.service.j2",
        "templates/fleet-agent.timer.j2",
        "README.md",
    ):
        assert (ROLE / rel).exists(), f"missing role file: {rel}"


def test_playbook_is_focused_on_the_fleet_and_limits_to_one_node():
    assert "92-fleet-agent" in PLAYBOOK
    assert re.search(r"^\s*hosts:\s*hermes\s*$", PLAYBOOK, re.M)
    assert "playbook-governance.yml" not in PLAYBOOK
    assert "92-fleet-agent" not in (ROOT / "playbook-governance.yml").read_text()


def test_role_fails_closed_off_debian():
    """A `when` on the assert makes it SKIP (not fail) when ansible_os_family is
    undefined — the exact vacuous-green trap role 91's review removed."""
    a = task("Debian or Ubuntu")["ansible.builtin.assert"]
    assert "ansible_os_family is defined" in a["that"]
    assert 'ansible_os_family == "Debian"' in a["that"]
    assert not task("Debian or Ubuntu").get("when")


# --------------------------------------------------------------------------- #
# collection is REUSED, not rebuilt
# --------------------------------------------------------------------------- #
def test_the_canonical_collector_and_agent_are_both_installed():
    install = task("Install the canonical collector")
    copies = install["ansible.builtin.copy"]
    dest = copies["dest"]
    assert dest == "{{ scripts_dir }}/{{ item }}"
    assert copies["src"] == "{{ repo_dir }}/scripts/fleet/{{ item }}"
    loop = install["loop"]
    assert "{{ fleet_agent_collector }}" in loop
    assert "{{ fleet_agent_script }}" in loop
    assert DEFAULTS["fleet_agent_collector"] == "fleet_health.py"
    assert DEFAULTS["fleet_agent_script"] == "fleet_agent.py"


def test_the_unit_refreshes_the_collector_before_publishing():
    assert "ExecStartPre=/usr/bin/python3 %h/.hermes/scripts/" in SERVICE
    assert "{{ fleet_agent_collector }}" in SERVICE.split("ExecStartPre", 1)[1]
    assert "ExecStart=/usr/bin/python3 %h/.hermes/scripts/{{ fleet_agent_script }}" in SERVICE


def test_the_agent_ships_the_p2_extended_collector():
    """The swap-thrash + metered-drain signals must reach the node, so the role
    copies fleet_health.py (the extended canonical collector) as well."""
    src = (ROOT / "scripts" / "fleet" / "fleet_health.py").read_text()
    assert "def swap_thrash(" in src
    assert "def metered_bandwidth(" in src
    assert "swap_thrash" in src and "bandwidth" in src


# --------------------------------------------------------------------------- #
# the event contract + the readback
# --------------------------------------------------------------------------- #
def test_event_kind_and_d_tags_are_data_driven():
    assert DEFAULTS["fleet_agent_event_kind"] == 30078
    assert DEFAULTS["fleet_agent_status_d"] == "fleet/status/{{ fleet_agent_node_id }}"


def test_readback_filters_by_the_d_coordinate_over_the_mesh_edge():
    t = task("Read the node's OWN status event back")
    cmd = _cmd_of(t)
    assert "req -k {{ fleet_agent_event_kind }}" in cmd
    assert "--tag d={{ fleet_agent_status_d }}" in cmd
    assert "ws://[{{ fleet_agent_fips_addr }}]:{{ fleet_agent_relay_port }}" in cmd
    # nak parses an OPEN stdin as JSON and stalls -> close it (role 91's trap)
    assert "< /dev/null" in cmd
    assert t.get("retries") and t.get("delay")
    assert t["ansible.builtin.shell"]["executable"] == "/bin/bash"


def test_readback_skips_in_check_mode():
    """deploy.sh runs a mandatory --check pass; in check mode the publish
    SKIPS, so no event exists and the readback would fail its retries."""
    t = task("Read the node's OWN status event back")
    assert "not ansible_check_mode" in (t.get("when") or [])
    assert "not ansible_check_mode" in (task("Publish one tick now").get("when") or [])


def test_the_mesh_address_is_discovered_not_hardcoded():
    disc = task("Discover the node's mesh address")
    assert "ip -6" in disc["ansible.builtin.command"]
    assert disc["changed_when"] is False
    # The address feeds `Environment=FLEET_RELAY_URL` in the service unit, so
    # `command` must NOT be skipped under --check (check_mode: false), or the
    # unit renders an empty relay URL.
    assert disc["check_mode"] is False


def test_the_mesh_address_is_discovered_before_the_units_render():
    """Executed finding (node-e, 2026-10-13): a node CANNOT resolve its OWN
    `ws://<npub>.fips` name — the local stub resolver answers `server
    misbehaving` and nak exits 3 — while a PEER resolves it fine (which is why
    P1's peer readback passed). The self-target must therefore be the raw fips0
    address, and it must be in hand BEFORE the unit templates it."""
    names = [t.get("name", "") for t in all_tasks()]
    disc = next(i for i, n in enumerate(names) if "Discover the node's mesh address" in n)
    render = next(i for i, n in enumerate(names) if "Render the fleet-agent unit files" in n)
    assert disc < render, "the mesh address must be discovered before the units render"


def test_the_unit_targets_the_raw_mesh_address_not_its_own_name():
    assert "Environment=FLEET_RELAY_URL=ws://[{{ fleet_agent_fips_addr }}]" in SERVICE
    # never the node's own name: the node cannot resolve `<npub>.fips` itself
    assert ".fips:" not in SERVICE


def test_the_inline_tick_passes_the_raw_mesh_relay():
    """argv, not a shell string — the IPv6 literal `ws://[fd..]:80` needs no
    quoting when no shell is involved."""
    argv = task("Publish one tick now")["ansible.builtin.command"]["argv"]
    assert "--relay" in argv
    assert argv[argv.index("--relay") + 1] == \
        "ws://[{{ fleet_agent_fips_addr }}]:{{ fleet_agent_relay_port }}"


def test_nak_is_required_before_enabling_the_publisher():
    stat = task("Stat the pinned nak binary")
    assert stat["ansible.builtin.stat"]["path"] == "{{ fleet_agent_nak_bin }}"
    req = task("Require nak before enabling")
    assert req["ansible.builtin.assert"]
    assert "fleet_agent_nak_stat" in str(req)


# --------------------------------------------------------------------------- #
# the unit (user scope — it needs the login user's fleet key)
# --------------------------------------------------------------------------- #
def test_the_units_are_user_scope_and_the_timer_is_enabled():
    svc = task("Enable and start the fleet-agent timer")
    assert svc["ansible.builtin.systemd"]["scope"] == "user"
    assert svc["ansible.builtin.systemd"]["enabled"] is True
    assert svc["ansible.builtin.systemd"]["name"] == "{{ fleet_agent_timer }}"


def test_the_service_is_a_bounded_oneshot():
    assert "Type=oneshot" in SERVICE
    assert "TimeoutStartSec=" in SERVICE
    assert "After=network-online.target fips.service" in SERVICE


def test_the_timer_cadence_is_the_sampling_window():
    """Consecutive ticks are the delta source for the rate signals, so the
    interval is a telemetry parameter — it must come from the var, not a literal."""
    assert "OnUnitActiveSec={{ fleet_agent_interval_s }}" in TIMER
    assert "OnBootSec={{ fleet_agent_interval_s }}" in TIMER
    assert DEFAULTS["fleet_agent_interval_s"] > 0


def test_handlers_reload_the_user_units():
    assert "Reload fleet-agent units" in HANDLERS_TEXT
    assert "scope: user" in HANDLERS_TEXT


# --------------------------------------------------------------------------- #
# secrets + idempotency
# --------------------------------------------------------------------------- #
def test_no_secret_material_is_committed():
    for f in ROLE.rglob("*"):
        if f.is_file() and f.suffix in (".yml", ".yaml", ".j2", ".md"):
            assert "nsec1" not in f.read_text(errors="ignore"), f"secret in {f}"
    # the role never reads or templates the key contents — it only names the path
    assert "fleet_agent_nsec_path" in TASKS_TEXT or "nsec" not in TASKS_TEXT.lower()


def test_the_role_stays_idempotent():
    for t in all_tasks():
        for mod, args in t.items():
            if not isinstance(args, dict):
                continue
            assert args.get("state") != "latest", (t.get("name"), mod)
    # user-owned files are written as the connecting user, never via become
    for t in all_tasks():
        c = t.get("ansible.builtin.copy")
        if isinstance(c, dict) and str(c.get("dest", "")).startswith("{{ scripts_dir }}"):
            assert not t.get("become"), t.get("name")


# --------------------------------------------------------------------------- #
# docs
# --------------------------------------------------------------------------- #
def test_readme_documents_the_netns_delta_and_the_two_events():
    low = README.lower()
    assert "option a" in low
    assert "netns" in low
    assert "sidecar-nostr-relay" in low
    assert "fleet/status/" in README and "fleet/heartbeat/" in README
    assert "30078" in README
    assert "unmetered" in low          # the VPS distinction
    assert "thrash" in low             # the swap rate, not the volume
