#!/usr/bin/env python3
"""Tests for D-138 price-only delivery health (health tiers + error rate)."""
from __future__ import annotations

import importlib.util
import math
import sys
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

import pricing_engine as pe  # noqa: E402

spec = importlib.util.spec_from_file_location("zp", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(spec); spec.loader.exec_module(zp)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    # ── health_pricing_factor error-rate tiers ──────────────────────────────
    h = pe.health_pricing_factor
    check("healthy", h(error_rate=0.0, samples=10) == 1.0)
    check("soft", h(error_rate=0.05, samples=10) == pe.HEALTH_PENALTY_SOFT)
    check("moderate", h(error_rate=0.2, samples=10) == pe.HEALTH_PENALTY_MODERATE)
    check("severe", h(error_rate=0.4, samples=10) == pe.HEALTH_PENALTY_SEVERE)
    check("breaker_inf", math.isinf(h(error_rate=0.6, samples=10)))
    check("boundary_50pct", math.isinf(h(error_rate=0.5, samples=10)))
    check("low_samples_ignored", h(error_rate=0.9, samples=2) == 1.0)
    check("legacy_failure_count", h(failure_count=4) == pe.HEALTH_PENALTY_MODERATE)
    check("legacy_breaker", math.isinf(h(failure_count=11)))

    # ── decayed delivery error rate ─────────────────────────────────────────
    zp._delivery_events.clear()
    zp._record_delivery("p", True)
    zp._record_delivery("p", False)
    rate, n = zp._delivery_stats("p")
    check("rate_half", 0.4 <= rate <= 0.6 and n == 2)
    for _ in range(6):
        zp._record_delivery("p", False)
    rate, n = zp._delivery_stats("p")
    check("rate_high", rate > 0.5 and n == 8)
    check("no_events_zero", zp._delivery_stats("nope") == (0.0, 0))
    # old events decay out of the window
    zp._delivery_events["q"] = [(time.time() - 100000, False)]
    check("window_prunes", zp._delivery_stats("q") == (0.0, 0))

    # ── funding is price-only, no time-based re-admit ───────────────────────
    check("funded_default", zp._is_provider_funded("fresh") is True)
    zp._mark_unfunded("cold")
    check("unfunded_false", zp._is_provider_funded("cold") is False)
    # no retry_after timer → stays unfunded even if a stale retry_after exists
    zp._provider_health["cold"]["retry_after"] = time.time() - 9999
    check("no_time_readmit", zp._is_provider_funded("cold") is False)
    check("unfunded_counts_failure", zp._delivery_stats("cold")[1] >= 1)
    zp._mark_funded("cold")
    check("funded_after_success", zp._is_provider_funded("cold") is True)
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
