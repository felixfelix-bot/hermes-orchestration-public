#!/usr/bin/env python3
"""Unit tests for D-128 Phase 8 balance/relief/deps logic (pure functions)."""
from __future__ import annotations

import sys
from pathlib import Path

FL = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FL))
import fleet_deps as deps  # type: ignore
import fleet_relief as relief  # type: ignore
import fleet_scheduler as fs  # type: ignore

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def test_transport_routing_fail_closed():
    pub = {"a": 1}
    priv = {"b": 1}
    check("public_route", fs._advertise_transport("a", pub, priv) == "public")
    check("private_route", fs._advertise_transport("b", pub, priv) == "private")
    check("unclassified_none", fs._advertise_transport("c", pub, priv) is None)
    check("fail_closed_no_maps", fs._advertise_transport("a", None, None) is None)


def test_mem_cap():
    orig = fs._mem_available_mb
    try:
        fs._mem_available_mb = lambda: 256
        check("mem_cap_zero_below_floor", fs._mem_cap() == 0)
        fs._mem_available_mb = lambda: 2048
        check("mem_cap_scales", fs._mem_cap() == 4)
    finally:
        fs._mem_available_mb = orig


def test_deps_classify():
    check("dep_router", deps.classify("python /x/zai_proxy.py").startswith("denylist:zai_proxy"))
    check("dep_gateway", deps.classify("hermes gateway run").startswith("denylist"))
    check("dep_active_work", deps.classify("node tsserver", "/home/u/worktrees/t_1/web", "S")
          == "active-work:/home/u/worktrees/t_1/web")
    check("dep_zombie_ok", deps.classify("node x", "/home/u/worktrees/t_1", "Z") is None)
    check("dep_normal_ok", deps.classify("python app.py", "/home/u", "S") is None)


def test_relief_pressure_and_operator():
    orig_mem, orig_thrash = relief.mem_available_mb, relief.swap_thrashing
    try:
        relief.mem_available_mb = lambda: 256
        relief.swap_thrashing = lambda *a, **k: True
        check("relief_critical", relief.pressure_level() == "critical")
        relief.swap_thrashing = lambda *a, **k: False
        check("relief_high_no_thrash", relief.pressure_level() == "high")
        relief.mem_available_mb = lambda: 8000
        check("relief_ok", relief.pressure_level() == "ok")
    finally:
        relief.mem_available_mb, relief.swap_thrashing = orig_mem, orig_thrash
    # disabled by default
    import os
    os.environ.pop("FLEET_RELIEF_ENABLE", None)
    check("relief_disabled_by_default", not relief.armed())


def test_relief_reclaim_dry_run_shape():
    r = relief.reclaim(dry_run=True)
    check("reclaim_dry_run", r["dry_run"] is True and "targets" in r)


if __name__ == "__main__":
    test_transport_routing_fail_closed()
    test_mem_cap()
    test_deps_classify()
    test_relief_pressure_and_operator()
    test_relief_reclaim_dry_run_shape()
    print(f"\n{PASS} checks passed")
