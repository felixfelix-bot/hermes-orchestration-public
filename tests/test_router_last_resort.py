#!/usr/bin/env python3
"""D-138 regression: an all-∞ pool is a LAST RESORT, not a delist.

Covers the 2026-09-16 "all providers exhausted (flat router)" 503 where every
paid lane was priced to +∞, skipped, and only quota-dead ollama lanes were
dialed:

  * ``zai_proxy._last_resort_candidates`` ranks priced-out lanes health-first so
    a bounded few can be dialed instead of an immediate 503.
  * ``flat_router.select_provider`` never emits a NaN effective cost (a Kalman
    blow-up prints ``$nan/M`` and NaN is not caught by ``math.isinf``).
"""
from __future__ import annotations

import importlib.util
import math
import sys
import time
import types
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


@dataclass
class _Cand:
    name: str
    dispatch_fn: object = object
    effective_cost: float = float("inf")


def _load_by_path(mod_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_zai_proxy():
    if str(ENG) not in sys.path:
        sys.path.insert(0, str(ENG))
    return _load_by_path("zp_lastresort_test", ENG / "zai_proxy.py")


HEALTH = {
    # name: (probe_bad, key_ok, funded, disabled)
    "healthy": (False, True, True, False),
    "probe_bad": (True, True, True, False),
    "key_bad": (False, False, True, False),
    "disabled": (False, True, True, True),
}


def _fake_flat_router() -> types.ModuleType:
    m = types.ModuleType("flat_router")
    m._probe_says_unhealthy = lambda n: HEALTH.get(n, (False, True, True, False))[0]
    m._is_key_healthy = lambda n: HEALTH.get(n, (False, True, True, False))[1]
    m._is_provider_funded = lambda n: HEALTH.get(n, (False, True, True, False))[2]
    m._is_manually_disabled = lambda n: HEALTH.get(n, (False, True, True, False))[3]
    return m


def test_last_resort_ranking():
    zp = _load_zai_proxy()
    real = sys.modules.get("flat_router")
    sys.modules["flat_router"] = _fake_flat_router()
    try:
        cands = [
            _Cand("disabled"), _Cand("key_bad"), _Cand("probe_bad"),
            _Cand("healthy"), _Cand("fallback", dispatch_fn=None),
        ]
        order = zp._last_resort_candidates(cands, 2)
        check("lr_limit", len(order) == 2)
        check("lr_healthy_first", order[0] == "healthy")
        check("lr_key_ok_second", order[1] == "probe_bad")
        check("lr_excludes_fallback", "fallback" not in order)
        check("lr_zero_limit", zp._last_resort_candidates(cands, 0) == [])
        # All-dead pool still returns the best-tier lane (bounded attempt > 503).
        check("lr_all_dead_still_returns",
              zp._last_resort_candidates([_Cand("disabled")], 2) == ["disabled"])
    finally:
        if real is not None:
            sys.modules["flat_router"] = real


def test_nan_price_guard():
    fr = _load_by_path("fr_nan_test", ENG / "flat_router.py")
    orig = fr._get_effective_cost
    fr._get_effective_cost = lambda name, model, difficulty="medium": float("nan")
    try:
        cands = fr.select_provider("glm-5.2")
    finally:
        fr._get_effective_cost = orig
    costs = [c.effective_cost for c in cands if c.name != "fallback"]
    check("nan_never_emitted",
          all(not (isinstance(c, float) and math.isnan(c)) for c in costs))
    check("nan_made_inf", all(math.isinf(c) for c in costs) if costs else True)


def test_admission_smooths_not_503():
    rs = _load_by_path("rs_admit_test", ENG / "router_state.py")
    rs.reset_inflight()
    for _ in range(rs.MAX_INFLIGHT_PER_LANE):
        rs.admit("laneX")
    check("admit_blocks_at_cap", rs.admit("laneX") is False)
    check("admit_force_overrides", rs.admit("laneX", force=True) is True)
    check("admit_force_balances_release",
          rs.inflight("laneX") == rs.MAX_INFLIGHT_PER_LANE + 1)
    rs.release("laneX")
    rs.reset_inflight()

    zp = _load_zai_proxy()
    zrs = zp._router_state
    zrs.reset_inflight()
    for _ in range(zrs.MAX_INFLIGHT_PER_LANE):
        zrs.admit("laneY")
    check("slot_sold_sheds",
          zp._acquire_slot("laneY", "sold", time.time() + 5) == "shed")
    check("slot_internal_never_503",
          zp._acquire_slot("laneY", "internal", time.time() + 1) == "ok")
    check("slot_force_reserved", zrs.inflight("laneY") > zrs.MAX_INFLIGHT_PER_LANE)
    zrs.reset_inflight()


def main():
    test_last_resort_ranking()
    test_nan_price_guard()
    test_admission_smooths_not_503()
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
