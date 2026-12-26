"""Contract tests for the mesh ingress rules rendered by roles/17-root-active.

AUDIT-2026-12-04 C2 + H3.

Two defects are pinned here:

1. `40-router.nft` was two UNscoped lines (`tcp dport 9099 accept`), exposing the
   LLM router — which has NO inbound request auth — and the placement
   coordinator to every peer on the FIPS mesh.
2. A hand-edited copy on the live node once added the comment "the router also
   requires the fleet bearer token at the mesh edge" BEFORE any such control
   existed — a phantom control, worse than no comment because it reads as fixed.
   The token is now real and enforced in TWO places (router_mesh_relay.py at the
   mesh edge, zai_proxy.py for non-loopback callers), so the comment is allowed
   again — but only for as long as the enforcement exists. The guard below ties
   the claim to the code instead of banning the words.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "17-root-active"
TASKS_TEXT = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = yaml.safe_load(TASKS_TEXT)


def _render_task() -> dict:
    for task in TASKS:
        if "router" in str(task.get("name", "")).lower() and "fips0" in str(task.get("name", "")):
            return task
    raise AssertionError("could not find the 40-router.nft render task")


def test_rules_are_source_scoped_never_bare_accept():
    """A bare `tcp dport 9099 accept` must never come back."""
    task = _render_task()
    content = task["ansible.builtin.copy"]["content"]
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            continue
        assert "ip6 saddr" in stripped or stripped.startswith(("{%", "#")), (
            f"unscoped rule rendered: {stripped!r}"
        )


def test_bearer_auth_claim_is_backed_by_real_enforcement():
    """Phantom-control guard: a claim of auth must be tied to actual code.

    The comment "the router also requires the fleet bearer token" was once pure
    fiction. Banning the words would now be wrong (the control exists); what must
    never happen is the claim surviving after the enforcement is removed. So
    assert the claim OR the enforcement, and require that any claim is matched by
    a token check in at least one of the two enforcement points.
    """
    lower_tasks = TASKS_TEXT.lower()
    proxy = (ROOT / "scripts" / "engine" / "zai_proxy.py").read_text()
    relay = (ROOT / "scripts" / "fleet" / "router_mesh_relay.py").read_text()

    enforced = ("x-router-token" in proxy.lower() and "compare_digest" in proxy) \
        or ("authorized(" in relay and "compare_digest" in relay)
    claims = "fleet bearer token" in lower_tasks

    assert not claims or enforced, (
        "the nft template claims fleet bearer auth but neither zai_proxy.py nor "
        "router_mesh_relay.py enforces a token — that is a phantom control"
    )


def test_coordinator_port_is_host_gated():
    """Only the host running the coordinator may open :9110.

    The mechanism is a fact computed per host (inventory hostname), not a flag a
    host_vars file has to remember to set — a missed flag is the failure mode
    that put :9110 on every node in the first place. So assert the GATING
    BEHAVIOUR: the value must be host-derived (never a bare `true`), and the
    template must put the :9110 rule inside that conditional.
    """
    gate = DEFAULTS.get("root_active_coordinator_here")
    assert gate is not None, "coordinator gate missing from defaults"
    assert gate is not True, (
        "a bare `true` would open :9110 on every node — it must be host-derived"
    )
    assert "inventory_hostname" in str(gate), (
        f"coordinator gate must be computed per host, got {gate!r}"
    )
    task = _render_task()
    content = task["ansible.builtin.copy"]["content"]
    assert "root_active_coordinator_here" in content
    assert "{% endif %}" in content
    # :9110 must sit INSIDE the conditional, not before it.
    guard_at = content.index("{% if root_active_coordinator_here | bool %}")
    coord_at = content.index("tcp dport {{ coordinator_port }}")
    assert coord_at > guard_at, "coordinator rule rendered outside its host gate"


def test_empty_allowlist_fails_closed():
    """An unresolvable roster must abort, not write an unscoped file."""
    names = " ".join(str(t.get("name", "")) for t in TASKS)
    assert "Refuse to write an unscoped mesh rule set" in names
    for task in TASKS:
        if "Refuse to write" in str(task.get("name", "")):
            assert "ansible.builtin.assert" in task
            assert "stdout_lines" in str(task["ansible.builtin.assert"]["that"])
            return
    raise AssertionError("fail-closed assert missing")


def test_allowlist_is_derived_from_the_roster_not_hand_maintained():
    assert DEFAULTS["root_active_nodes_file"].endswith("state/fleet/nodes.json")
    # The default must stay empty so a derivation failure cannot fall back to
    # a hand-maintained list that silently goes stale.
    assert DEFAULTS["router_coordinator_allow_cidrs"] == []


# ── relay unit ownership (audit 2026-12-04 C2 follow-up) ────────────────────
# The design converged on TWO units, not three:
#   router-share-forward.service  --mode serve   (leader half, fips0 bind)
#   router-forward.service        --mode inject  (follower half, loopback bind)
# A third `router-mesh-relay.service` was proposed and then dropped: it would
# have bound the same port as router-forward.service. These tests pin the
# two-unit design so the third cannot come back by accident.

def test_router_units_run_the_relay_in_the_right_mode():
    serve = (ROOT / "systemd" / "router-share-forward.service").read_text()
    fwd = (ROOT / "systemd" / "router-forward.service").read_text()
    assert "--mode serve" in serve, "leader half must be --mode serve"
    assert "--mode inject" in fwd, "follower half must be --mode inject"
    # a raw byte relay cannot authenticate; socat must not be the transport
    assert "socat" not in serve.split("ExecStart=")[1].splitlines()[0]
    assert "socat" not in fwd.split("ExecStart=")[1].splitlines()[0]


def test_inject_unit_binds_loopback_only():
    """Inject holds the fleet credential; a routable bind is a confused deputy."""
    fwd = (ROOT / "systemd" / "router-forward.service").read_text()
    execs = [ln for ln in fwd.splitlines() if ln.startswith("ExecStart=")]
    assert execs
    assert "--listen 127.0.0.1" in execs[0], execs[0]


def test_only_two_relay_units_exist():
    """No third relay unit may be reintroduced (it would clash on :9099)."""
    units = {p.name for p in (ROOT / "systemd").glob("*relay*")}
    assert "router-mesh-relay.service" not in units, (
        "a third relay unit would bind :9099 alongside router-forward.service"
    )

# ── enablement (survives reboot) ────────────────────────────────────────────
# Templating a unit and restarting it is NOT deployment: `enabled` is the only
# bit that survives a reboot. Live node-f proved the gap — router-share-forward
# was ACTIVE but DISABLED, so the authenticated leader would vanish on restart
# while every check inside the converge still read green.

def _relay_enablers():
    out = []
    for t in TASKS:
        svc = t.get("ansible.builtin.systemd", {})
        if svc.get("enabled") is True and "forward" in str(svc.get("name", "")):
            out.append((t, svc))
    return out


def test_each_relay_unit_is_explicitly_enabled():
    names = {str(svc["name"]) for _, svc in _relay_enablers()}
    assert "router-share-forward.service" in names, (
        "leader half is active-but-disabled: it disappears on reboot"
    )
    assert "router-forward.service" in names, "follower half is never enabled"


def test_relay_enablement_is_gated_per_role():
    pairs = {str(svc["name"]): str(t.get("when", "")) for t, svc in _relay_enablers()}
    serve_when = pairs.get("router-share-forward.service", "")
    inject_when = pairs.get("router-forward.service", "")
    assert "root_active_role" in serve_when and "root_active_role" in inject_when
    assert "root_active_leader" in serve_when, (
        "the fips0-serving unit must only be enabled on the leader"
    )
    assert "!=" in inject_when, (
        "the follower unit must not be enabled on the leader as well"
    )


def test_enablement_starts_the_unit_too():
    for t, svc in _relay_enablers():
        assert svc.get("state") == "started", (
            f"{svc.get('name')} enables at boot but is not started now"
        )


def test_non_owner_unit_is_actively_disabled():
    """A node running both halves ends up with two listeners on :9099."""
    disablers = [
        t for t in TASKS
        if t.get("ansible.builtin.systemd", {}).get("enabled") is False
    ]
    assert disablers, "nothing ever disables the unit the host does not own"
    when = str(disablers[0].get("when", ""))
    assert "root_active_role" in when


def test_relay_enablement_yields_to_role_50_shared_mode():
    """roles 17 and 50 both render router-forward.service.

    Without this gate 50's lease watcher stops the forwarder and 17's
    `enabled: true` restarts it — a flap neither role can observe.
    """
    gated = [
        t for t in TASKS
        if t.get("ansible.builtin.systemd", {}).get("enabled") is not None
        and "forward" in str(t.get("ansible.builtin.systemd", {}).get("name", ""))
    ]
    assert len(gated) >= 3, "expected 2 enablers + 1 disabler"
    for t in gated:
        assert "router_ha_shared_enabled" in str(t.get("when", "")), (
            f"{t.get('name')} can fight role 50's lease watcher"
        )
