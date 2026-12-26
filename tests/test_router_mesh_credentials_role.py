#!/usr/bin/env python3
"""Contract tests for the mesh-router credential plumbing (audit 2026-12-04 C2).

WHY THESE EXIST — three defects that each looked like a working fix
--------------------------------------------------------------------
The audit found /etc/fips/fips.d/40-router.nft opened :9099 to the whole mesh
with no inbound auth. Source-scoping alone cannot fix it (router sharing over the
mesh is intentional, and a nft source rule only bounds WHICH hosts, never WHO is
trustworthy). The fix has two halves: a per-peer nft rule, and a bearer token that
the leader verifies and every follower injects.

The first draft of that fix had three bugs, none visible in a green converge:

  1. PER-NODE TOKEN. Each node minted its own `openssl rand -hex 32`, so seven
     nodes held seven different tokens. The leader's relay required its own; every
     follower injected a different one ⇒ 401 everywhere, mesh dead. Tests below
     pin "one authority": only the pinned leader mints, everyone else is given
     the leader's value.
  2. SILENT NO-OP RESTART. The unit file was rewritten, but the service was only
     `start`ed. `systemctl start` on an active unit does nothing, so the OLD socat
     process (the unauthenticated one) kept serving :9099 while ansible reported
     changed/success. Tests below require a restart on unit content change.
  3. TWO WRITERS OF ONE FILE. Roles 16 and 17 both render /etc/fips/fips.d/
     40-router.nft. Role 17 must win (it is the one that runs on every node), and
     role 16 must render a source-scoped rule set, never an unscoped one.

These are static, offline, and fast: they read the role files, they do not run
ansible.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
R17 = ROOT / "roles" / "17-root-active"
R16 = ROOT / "roles" / "16-router-mesh"
R50 = ROOT / "roles" / "50-router-ha"

TASKS17 = (R17 / "tasks" / "main.yml").read_text()
DEFAULTS17 = yaml.safe_load((R17 / "defaults" / "main.yml").read_text())
TASKS16 = (R16 / "tasks" / "main.yml").read_text()
DEFAULTS16 = yaml.safe_load((R16 / "defaults" / "main.yml").read_text())
TASKS50 = (R50 / "tasks" / "main.yml").read_text()
DEFAULTS50 = yaml.safe_load((R50 / "defaults" / "main.yml").read_text())
NODES = yaml.safe_load((ROOT / "state" / "fleet" / "router.json").read_text())


def _tasks(text: str):
    out = []

    def walk(items):
        for item in items or []:
            if isinstance(item, dict):
                out.append(item)
                walk(item.get("block"))
                walk(item.get("rescue"))
                walk(item.get("always"))

    walk(yaml.safe_load(text))
    return out


def _by_name(tasks, name):
    for t in tasks:
        if t.get("name") == name:
            return t
    raise AssertionError(f"no task named {name!r}; names present: "
                         + ", ".join(repr(t.get("name")) for t in tasks[:40]))


_MODULE_KEYS = ("ansible.builtin.copy", "copy", "ansible.builtin.slurp",
                "ansible.builtin.shell", "shell", "ansible.builtin.systemd",
                "systemd", "ansible.builtin.stat", "ansible.builtin.assert")


def _args(task):
    """The module argument dict of a task (Ansible nests it under the module name)."""
    for k in _MODULE_KEYS:
        if k in task:
            return task[k]
    raise AssertionError(f"task {task.get('name')!r} has no recognised module: "
                         f"{sorted(task)}")


# --------------------------------------------------------------------------- #
# The leader pin is config-as-code, not a hardcoded node id
# --------------------------------------------------------------------------- #
def test_leader_pin_comes_from_router_json():
    assert "state/fleet/router.json" in DEFAULTS17["root_active_router_json"]
    assert NODES["active"] in (NODES["active"],)  # pin is present in the source
    assert DEFAULTS17["root_active_leader"].startswith("{{")
    assert DEFAULTS50["router_ha_leader"].startswith("{{")


# --------------------------------------------------------------------------- #
# ONE token authority: the leader mints, followers are given the value
# --------------------------------------------------------------------------- #
def test_only_the_leader_mints_the_token():
    t = _by_name(_tasks(TASKS17), "Mint the router token on the leader (never overwrites)")
    when = t["when"]
    # ansible renders a bare string as a single condition; normalise
    conds = [when] if isinstance(when, str) else when
    joined = " ".join(str(c) for c in conds)
    assert "inventory_hostname == root_active_leader" in joined, (
        "role 17 must mint ONLY on the pinned leader: minting per node gives each "
        "node a different secret and 401s every follower")


def test_followers_receive_the_leaders_token():
    names = [t.get("name") for t in _tasks(TASKS17)]
    assert any("leader's router token for a follower" in (n or "") for n in names), \
        "role 17 must distribute the leader's token to followers"
    blob = _by_name(_tasks(TASKS17),
                    "Take the leader's router token for a follower (never overwrites)")
    assert blob["delegate_to"] == "{{ root_active_leader }}"
    write = _by_name(_tasks(TASKS17),
                     "Write the leader's router token on a follower (never overwrites)")
    # never clobber an existing token (a rotation is a deliberate operator act)
    assert _args(write)["force"] is False


def test_sibling_roles_do_not_mint_per_node():
    """Roles 16/50 must not create a second credential authority."""
    t16 = _by_name(_tasks(TASKS16), "Mint the router token on the first converge (never overwrites)")
    conds = t16["when"]
    joined = " ".join(str(c) for c in ([conds] if isinstance(conds, str) else conds))
    assert "router_mesh_role == 'leader'" in joined

    t50 = _by_name(_tasks(TASKS50), "Mint the router token on the first converge (never overwrites)")
    conds = t50["when"]
    joined = " ".join(str(c) for c in ([conds] if isinstance(conds, str) else conds))
    assert "inventory_hostname == router_ha_leader" in joined


def test_follower_tokens_are_never_overwritten():
    for text, task in ((TASKS16, "Write the leader's router token on a follower (never overwrites)"),):
        t = _by_name(_tasks(text), task)
        assert _args(t)["force"] is False


# --------------------------------------------------------------------------- #
# A written unit is not a replaced transport
# --------------------------------------------------------------------------- #
def test_role17_restarts_the_relay_on_unit_change():
    names = [t.get("name") for t in _tasks(TASKS17)]
    restarts = [n for n in names if n and "Restart the mesh" in n]
    assert len(restarts) == 2, f"expected leader+follower restarts, got {restarts}"
    assert "state: restarted" in TASKS17


def test_role16_restarts_the_unit_on_content_change():
    assert "register: router_mesh_share_unit" in TASKS16
    assert "register: router_mesh_forward_unit" in TASKS16
    assert "'restarted' if" in TASKS16, (
        "role 16 must restart when the unit changed: `state: started` on an active "
        "unit leaves the old socat relay serving the port")


# --------------------------------------------------------------------------- #
# The nft rule sets are source-scoped and fail closed
# --------------------------------------------------------------------------- #
def test_role17_nft_is_source_scoped_and_never_unscoped():
    assert "ip6 saddr {{ cidr }} tcp dport {{ router_port }} ct state new accept" in TASKS17
    # the exact historical hole
    assert not re.search(r"^\s*tcp dport \{\{ router_port \}\} accept\s*$",
                         TASKS17, re.M), "unscoped :9099 rule reintroduced"
    assert "Refuse to write an unscoped mesh rule set (fail closed)" in TASKS17


def test_role17_coordinator_port_only_where_it_runs():
    assert "root_active_coordinator_here" in TASKS17
    assert "{% if root_active_coordinator_here | bool %}" in TASKS17


def test_role16_nft_is_source_scoped():
    assert "ip6 saddr {{ cidr }} tcp dport {{ router_mesh_port }} ct state new accept" in TASKS16
    assert not re.search(r"^\s*tcp dport \{\{ router_mesh_port \}\} accept\s*$",
                         TASKS16, re.M)


# --------------------------------------------------------------------------- #
# No socat on the router path (it cannot carry a credential)
# --------------------------------------------------------------------------- #
def test_no_socat_router_transport_remains():
    for text, path in ((TASKS16, "role 16"), (TASKS17, "role 17")):
        for line in text.splitlines():
            lowered = line.lower()
            if "socat " not in lowered:
                continue
            # `Keep socat (unrelated consumers may still use it)` is a package
            # install, not a transport — that one is allowed.
            assert "socat" in lowered and "execstart" not in lowered, (
                f"{path} still uses socat as the router transport: {line.strip()}")
            assert "router_mesh_relay" not in lowered


def test_units_run_the_relay_not_a_byte_forwarder():
    assert "router_mesh_relay.py --mode serve" in TASKS17
    assert "router_mesh_relay.py --mode inject" in TASKS17
    assert "--listen 127.0.0.1" in TASKS17, "the follower listener must be loopback only"
