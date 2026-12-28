#!/usr/bin/env python3
"""Contract tests: CobradorWave host swap churn is config-as-code (t_7870ceb8).

Root cause (measured 2026-10-09, live):
  1. CHRONIC — a hand-edited /etc/sysctl.d/99-zram-hermes.conf set
     vm.swappiness=180 (zram-generator's recommended *tuned-desktop* profile).
     It beat the older 99-swappiness.conf(=10) lexicographically (z > s), so a
     7 GB RAM box held ~4 GB in a zram0(3.5G)↔16G-swapfile↔RAM swap cycle
     around the clock (sar -W: continuous pswpin/out since Oct 5).
  2. BURST — state-db-guard's quick_check on the 1.2 GB manager state.db can
     never finish inside the 45 s per-DB child timeout (full B-tree read =
     573 s measured), so every 15-min probe burned 45 s CPU + ~1 GB page-cache
     eviction for a guaranteed 'unknown', and state-db-snapshot copied ~1.2 GB
     twice an hour (~115 GB/day of writes on a 93%-full disk).

Nothing here touches a host — every assertion reads a repo file, the same
pattern as test_node_pressure_hardening.py (D-166).
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _inventory_host(host: str) -> dict[str, str]:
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
    return (ROOT / rel).read_text()


# ── suspect 1 (chronic): declared swappiness + drift-file management ─────────

def test_node-a_declares_zram_sane_swappiness():
    """The inventory must declare the value role 60 enforces; without it the
    hand-edited 99-zram-hermes.conf (180) keeps winning the sysctl merge."""
    assert _inventory_host("node-a")["node_reclaim_swappiness"] == "100"


def test_node_reclaim_manages_away_stray_sysctl_hand_edits():
    """99-zram-hermes.conf and 99-swappiness.conf were hand edits (dpkg
    orphans). Whatever file survives the converge, the DECLARED value must be
    the one lexicographically last under /etc/sysctl.d/, so role 60 must
    remove the stray zram file (or any file that would outrank 99-node-reclaim)."""
    t = _text("roles/60-node-reclaim/tasks/main.yml")
    assert "99-zram-hermes.conf" in t, "role 60 must manage the stray hand-edit away"
    assert "node_reclaim_sysctl_cleanup" in t, "cleanup must be toggleable inventory data"


def test_node_reclaim_handles_zram_config_provider():
    """CobradorWave's zram comes from the zram-config package (NOT zramswap);
    /usr/bin/init-zram-swapping never touches swappiness, but the role must
    still work on either provider: the zramswap tasks must be guarded so a
    zram-config host doesn't get a bogus /etc/default/zramswap."""
    t = _text("roles/60-node-reclaim/tasks/main.yml")
    assert "zramswap_package_only" in t, "zramswap-specific tasks must be package-guarded"
    assert "'zram-config'" in t, "the zram-config provider must be recognised"


# ── suspect 2 (burst): probe cost is bounded by config, not by hope ──────────

# Measured 2026-10-14 on CobradorWave (live, 4 cores / 7172 MiB): the guard's
# systemd "memory peak" tracks the BYTES IT READS, because the page cache it
# touches is charged to the unit's cgroup. The live tick probed 12 profiles /
# ~1.63 GB and peaked 1.1-1.2 GB. `PRAGMA quick_check` reads the whole B-tree at
# disk speed; the probe's own sizing is "45 s covers roughly 600-800 MB warm",
# i.e. ~13-18 MB/s -> use a conservative 15 MB/s floor.
PROBE_MB_PER_S_FLOOR = 15
# The skip threshold must be a size the per-DB timeout can actually cover with
# margin. A threshold AT (or above) the timeout boundary is a NO-OP guard: the
# store it exists to protect against — worker-base, 694 MiB — sat *under* the
# old 700 MiB value, so it was fully probed every tick, burning the child
# timeout plus ~700 MB of page cache for a borderline verdict.
PROBE_BUDGET_FRACTION = 0.4


def _health_module():
    """Load scripts/fleet/state_db_health.py without importing the package."""
    import importlib.util
    import sys as _sys
    path = ROOT / "scripts" / "fleet" / "state_db_health.py"
    spec = importlib.util.spec_from_file_location("_sdh_for_policy_test", path)
    mod = importlib.util.module_from_spec(spec)
    _sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_guard_skip_threshold_is_derived_from_budget_not_hard_coded():
    """The size skip must be derived (budget / k), not pinned to a literal.

    History: a hard-coded 256 MiB cap existed to stop each 15-min tick reading
    ~1.63 GB of live DBs on CobradorWave (1.1-1.2 GB cgroup peak + ~60 s CPU,
    because the guard's cgroup memory peak tracks the bytes it reads). That was
    a real problem, but the cap answered it by reporting 'unknown' for every
    store above 256 MiB — so on node-f a healthy 3.09 GB manager store was
    unclassifiable by construction (t_495b797b).

    The fix keeps the I/O bound and removes the blindness: k (seconds per MiB,
    measured on this hardware) derives BOTH the per-DB timeout and the skip
    threshold from the tick budget, so the skip can only fire on a store the
    budget genuinely cannot walk — and that skip is now loud, not silent.
    """
    import json
    policy = json.loads(_text("state/fleet/state_db_guard.json"))
    mod = _health_module()
    assert "probe_skip_above_bytes" not in policy, (
        "a pinned size cap is the defect: it skips healthy stores by construction")
    k = policy["probe_seconds_per_mb"]
    budget = policy["probe_budget_s"]
    derived = mod.probe_skip_above_bytes(policy)
    assert derived == int(budget / k * 1024 * 1024)
    # The bound must still exist (an unbounded tick is the swap-churn regression)
    # but it can no longer hide the largest store on the fleet.
    assert derived > 3_090_116_608, (
        f"derived skip {derived / 1048576:.0f} MiB excludes a healthy 3.09 GB "
        "store from probing — that is blindness, not a budget")
    # And the per-DB guard for that store must actually cover its measured walk.
    assert mod.probe_timeout_s(3_090_116_608, policy) >= 122.1
    assert mod.probe_timeout_s(1_556_430_848, policy) >= 305.9


def test_state_health_defaults_carry_the_new_cadence():
    """Snapshot interval 900 -> 3600 (hourly recovery point; 15-min copies were
    ~115 GB/day). Guard interval stays 900 (its state file is a liveness
    signal with TIMER_STALE_S=1800 in fleet_component_health)."""
    defaults = yaml.safe_load(
        _text("roles/23-state-health/defaults/main.yml"))
    assert defaults["state_db_snapshot_interval_s"] == 3600
    assert defaults["state_db_guard_interval_s"] == 900


def test_timers_are_rendered_not_static():
    """The interval knobs were dead config before: static timers with a
    hardcoded 900. The .j2 templates must exist and the static files must be
    gone (rendered by role 23 like state-db-snapshot.service.j2)."""
    assert (ROOT / "systemd" / "state-db-guard.timer.j2").exists()
    assert (ROOT / "systemd" / "state-db-snapshot.timer.j2").exists()
    assert not (ROOT / "systemd" / "state-db-guard.timer").exists()
    assert not (ROOT / "systemd" / "state-db-snapshot.timer").exists()


# ── wiring: role 60 must run on the node playbook, not only by hand ──────────

def test_node_reclaim_is_wired_into_the_node_playbook():
    """Role 60 lived only in playbook-node-reclaim.yml (run by hand once, then
    never again = drift). ADR-012: every node runs the same roles; the role
    self-gates on node_reclaim_swappiness being declared for the host."""
    play = yaml.safe_load(_text("playbook-node.yml"))
    names = []
    for entry in play[0]["roles"]:
        names.append(entry if isinstance(entry, str) else entry.get("role"))
    assert "60-node-reclaim" in names


# ── focused converge path: role 23 must be reachable without the full node play ─


def _roles(play: dict) -> list[str]:
    return [e if isinstance(e, str) else e.get("role") for e in play["roles"]]


def _pre_task_dir_specs(play: dict) -> set[tuple[str, str, str]]:
    """Every (path, owner, mode) a pre_task creates with `state: directory`.

    Handles both a `loop:`/`with_items:` list and a plain `path:` — an added
    non-loop dir task must be as visible as a dropped loop entry (cold-review
    finding: a loop-only reader let `path:`-direct adds slip past the
    set-equality claim in the docstring).
    """
    out: set[tuple[str, str, str]] = set()
    for task in play.get("pre_tasks", []) or []:
        params = task.get("ansible.builtin.file") or task.get("file") or {}
        if (params.get("state") or "").strip() != "directory":
            continue
        paths = task.get("loop", task.get("with_items"))
        if paths is None:
            paths = [params.get("path")] if params.get("path") else []
        if isinstance(paths, (str, dict)):   # `loop: "{{ x }}"` — not expandable here
            continue
        for p in paths:
            out.add((str(p), str(params.get("owner", "")), str(params.get("mode", ""))))
    return out


def test_role_23_is_convergeable_without_the_full_node_playbook():
    """t_e5cf5439: role 23 was reachable ONLY through the full playbook-node.yml,
    so the merged PR #430/#508 role-23 config could not be made live while a long
    playbook-governance.yml converge held the shared deploy lock. The focused
    playbook must apply role 23 alone, to the same host group, with facts ON —
    role 23 renders {{ ansible_user_dir }}/.config/systemd/user, which is a fact
    (a gather_facts: false copy of this play fails on a real host)."""
    play = yaml.safe_load(_text("playbook-state-health.yml"))
    assert len(play) == 1, "focused playbook must be a single play"
    p = play[0]
    assert p["hosts"] == "hermes", "same host group as playbook-node.yml (ADR-012)"
    assert p["gather_facts"] is True, "role 23 needs ansible_user_dir facts"
    assert _roles(p) == ["23-state-health"], "must apply role 23 and nothing else"


def test_focused_playbook_keeps_the_node_playbooks_base_dir_guarantee():
    """Role 23 copies into bot_dir/scripts_dir before 00-bootstrap would create
    them. playbook-node.yml pre-creates those dirs; a focused playbook that omits
    them converges to 'dest directory does not exist' on a fresh node. The specs
    are compared as a set, so ADDING a dir, or changing owner/mode on one, is as
    much a drift as dropping it."""
    node = yaml.safe_load(_text("playbook-node.yml"))[0]
    focused = yaml.safe_load(_text("playbook-state-health.yml"))[0]
    node_specs = _pre_task_dir_specs(node)
    focused_specs = _pre_task_dir_specs(focused)
    assert node_specs, "node playbook base-dir pre_tasks must be readable"
    assert focused_specs == node_specs, \
        "focused playbook pre_tasks must create the same (path, owner, mode) dirs"


def test_role_23_stays_in_the_uniform_node_playbook():
    """The focused playbook is an escape hatch, not a substitute: ADR-012 keeps
    every node running role 23 from playbook-node.yml."""
    node = yaml.safe_load(_text("playbook-node.yml"))[0]
    assert "23-state-health" in _roles(node)
