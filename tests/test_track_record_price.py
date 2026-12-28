#!/usr/bin/env python3
"""ADR-016 track-record: the decayed delivery error rate drives the price.

The lane's accumulated record (error_rate + sample count from
``router_state.delivery_stats``) must reach ``health_pricing_factor`` as the
PRIMARY health term, so an intermittently-failing lane is priced up even when a
lucky success reset the consecutive ``failure_count``.
"""
from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
SRC = ENG / "src"
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def _load(mod_name, path):
    spec = importlib.util.spec_from_file_location(mod_name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = m
    spec.loader.exec_module(m)
    return m


def main():
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    pe = _load("pe_track_test", SRC / "pricing_engine.py")

    # error_rate only bites once there are enough samples.
    check("cold_rate_ignored",
          pe.health_pricing_factor(failure_count=0, error_rate=0.9, samples=1) == 1.0)
    # 50%+ decayed errors -> unroutable (+inf), even with failure_count=0.
    check("breaker_at_50pct",
          math.isinf(pe.health_pricing_factor(0, False, error_rate=0.55, samples=10)))
    check("severe_30pct",
          pe.health_pricing_factor(0, False, error_rate=0.35, samples=10) == 10.0)
    check("moderate_15pct",
          pe.health_pricing_factor(0, False, error_rate=0.15, samples=10) == 3.0)
    check("soft_5pct",
          pe.health_pricing_factor(0, False, error_rate=0.05, samples=10) == 1.5)
    check("clean_rate_is_one",
          pe.health_pricing_factor(0, False, error_rate=0.0, samples=10) == 1.0)
    # A record overrides a reset failure_count: the whole point of the migration.
    check("record_overrides_reset_counter",
          pe.health_pricing_factor(0, False, error_rate=0.15, samples=10) == 3.0)

    # The price_kalman re-export must forward the record args too (flat_router
    # imports health_pricing_factor from there).
    pk = _load("pk_track_test", SRC / "price_kalman.py")
    try:
        v = pk.health_pricing_factor(0, False, error_rate=0.15, samples=10)
        check("price_kalman_forwards_record", v == 3.0)
    except TypeError:
        check("price_kalman_forwards_record", False)

    # compute_effective_price threads them through as well.
    eff = pe.compute_effective_price(
        base_rate=1.0, provider="deepseek", quota_pct=0.0,
        failure_count=0, breaker_tripped=False, error_rate=0.15, samples=10)
    check("compute_effective_price_uses_record", eff >= 3.0)
    eff_clean = pe.compute_effective_price(
        base_rate=1.0, provider="deepseek", quota_pct=0.0,
        failure_count=0, breaker_tripped=False, error_rate=0.0, samples=10)
    check("compute_effective_price_clean_cheaper", eff_clean < eff)

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
