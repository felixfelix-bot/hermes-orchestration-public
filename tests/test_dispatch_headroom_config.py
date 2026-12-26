"""Guard tests for state/fleet/dispatch_headroom.yaml (config-as-code).

Pins the dispatch-governor policy invariants that this repo OWNS (the fold
semantics themselves live in hermes-agent's gateway/dispatch_headroom.py and are
covered by that repo's tests/test_dispatch_headroom.py).

Invariants pinned here:

* ``llm``      — HARD. 2026-10-03: a dry provider pool must hold dispatch
                 (target 0) instead of spawning soft_floor workers straight into
                 guaranteed 503s, burning a full context each.
* resource safety (memory / disk / swap) — HARD. Breaching these can OOM the box
                 or fill the disk mid-write.
* ``cpu_load`` — SOFT. 2026-09-28 the absolute load gate starved the whole fleet
                 AND blocked the disk reaper that would have relieved the
                 pressure; 2026-10-08 the same gate (1.5/core, i.e. load 6.0 on
                 4 cores) parked ~819 ready tasks at load 14.8-34.8 while every
                 other dimension read 1.0 and the market price was fine. CPU is
                 a load *average* that counts uninterruptible I/O wait and cron
                 churn, so a busy-but-serviceable box must throttle to
                 ``soft_floor`` workers, never to zero. The 2026-09-30 state.db
                 symptom that motivated the hard gate is addressed by the low
                 soft_floor (1), not by zeroing the fleet.
"""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
POLICY = yaml.safe_load(
    (ROOT / "state" / "fleet" / "dispatch_headroom.yaml").read_text()
)


def test_llm_is_a_hard_critical_dimension():
    # An undeliverable provider pool must hold dispatch (target 0), not
    # degrade to soft_floor.
    assert "llm" in POLICY["critical_dimensions"]


def test_cpu_is_soft_not_critical():
    # A CPU-only breach must never hard-zero the fleet: it throttles to
    # soft_floor. Only safety dimensions and the llm verdict may zero dispatch.
    assert "cpu_load" not in POLICY["critical_dimensions"], (
        "cpu_load must stay SOFT — a hard CPU gate parks the entire fleet on a "
        "busy-but-serviceable box (2026-09-28 and 2026-10-08 incidents)"
    )


def test_cpu_bands_are_per_core_and_realistic():
    crit = float(POLICY["cpu_load_crit_per_core"])
    soft = float(POLICY["cpu_load_soft_per_core"])
    assert 0 < soft < crit, "soft band must sit strictly below the critical band"
    # 1.5/core (load 6.0 on 4 cores) is a normally-busy box, not a critical one.
    assert crit >= 2.0, "a critical CPU band below 2.0/core parks ordinary load"
    # The board's own report was load 14.8-34.8 on 4 cores => 3.7-8.7/core.
    assert crit <= 8.0, "a critical band that never trips makes CPU ungoverned"


def test_resource_safety_dimensions_present():
    crit = set(POLICY["critical_dimensions"])
    assert {"memory_pct", "disk_used_pct", "swap_used_pct"} <= crit


def test_soft_floor_is_bounded():
    # >1 re-creates the 2026-09-30 state.db-under-load symptom; 0 removes the
    # only reason CPU can be soft at all.
    assert int(POLICY["soft_floor"]) == 1


def test_saturated_cpu_still_dispatches_at_least_one_worker():
    """End-to-end: the *deployed* policy must yield >=1 worker on a CPU-pegged box.

    Uses the real fold from the hermes-agent checkout (the code that consumes
    this policy) when it is importable; skips where the gateway is absent so a
    docs/config-only checkout still tests clean.
    """
    gw = Path.home() / ".hermes" / "hermes-agent"
    if not (gw / "gateway" / "dispatch_headroom.py").exists():
        pytest.skip("hermes-agent gateway not present; fold semantics tested upstream")
    import importlib.util
    import sys

    sys.path.insert(0, str(gw))
    spec = importlib.util.spec_from_file_location(
        "gw_dispatch_headroom", gw / "gateway" / "dispatch_headroom.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cores = 4
    raw = {"cpu_load": 20.0, "memory_pct": 40.0, "swap_used_pct": 10.0,
           "disk_used_pct": 50.0}
    policy = mod.load_policy(home=str(Path.home()))
    # The deployed policy must win over the code defaults for this assertion.
    policy.update(POLICY)

    per_dim = mod.resource_headroom(raw, policy, cores)
    assert per_dim["cpu_load"] == 0.0, "load 20 on 4 cores is a CPU breach"
    target = mod.fold_target(
        per_dim, policy["critical_dimensions"], static_cap=3,
        soft_floor=int(policy["soft_floor"]),
    )
    assert target >= 1, (
        f"saturated CPU + healthy memory/swap/disk must still dispatch >=1 "
        f"worker, got {target} (per_dim={per_dim})"
    )


def test_hard_gates_still_zero_the_fleet():
    """Companion: a genuine safety/llm breach must still hold dispatch (target 0)."""
    gw = Path.home() / ".hermes" / "hermes-agent"
    if not (gw / "gateway" / "dispatch_headroom.py").exists():
        pytest.skip("hermes-agent gateway not present")
    import importlib.util
    import sys

    sys.path.insert(0, str(gw))
    spec = importlib.util.spec_from_file_location(
        "gw_dispatch_headroom_hard", gw / "gateway" / "dispatch_headroom.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    policy = mod.load_policy(home=str(Path.home()))
    policy.update(POLICY)
    per_dim = {"cpu_load": 0.0, "memory_pct": 0.0, "swap_used_pct": 1.0,
               "disk_used_pct": 1.0, "llm": 1.0}
    assert mod.fold_target(per_dim, policy["critical_dimensions"], 3, 1) == 0
    # ...and so must a dry provider pool, with resources healthy.
    per_dim = {"cpu_load": 1.0, "memory_pct": 1.0, "swap_used_pct": 1.0,
               "disk_used_pct": 1.0, "llm": 0.0}
    assert mod.fold_target(per_dim, policy["critical_dimensions"], 3, 1) == 0
