#!/usr/bin/env python3
"""A GENERATION latch must expire even while cheap ticks keep the row fresh.

2026-11-30, live: `ollama_cloud` was priced +inf for two hours. The probe file
was being rewritten every 2 minutes, so `_PROBE_MAX_AGE_S` (900 s) never fired
and `test_probe_health_staleness.py` was satisfied — the row WAS fresh. But the
deep generation probe only runs every `--deep-every` (default 5) ticks, i.e.
about every 10 minutes, and `_merge_hysteresis` CARRIES `gen_ok`/`gen_dead`
across every cheap tick. So a single 402/403 latch outlives the evidence that
produced it: `gen_dead` kept being replayed from a stale deep result while the
lane's own capacity showed 62% of a weekly window free.

Cost while latched: 1,884 DeepSeek calls in two hours (~$14/day) that belonged
on the subscription lane.

The rule this pins: generation evidence older than a bounded window must not
pin a lane. Falling back to optimistic health is correct here — a lane wrongly
trusted recovers on the next real failure, whereas a lane wrongly benched
silently moves paid traffic, and no monitor noticed.

Requires a `gen_ts` stamp on every deep result.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))

import flat_router  # noqa: E402

LANE = "ollama_cloud"
MAX_AGE = 1800.0  # 30 min: 3 deep cycles at the default cadence


def _wire(mod, probe: Path, clock, monkeypatch) -> None:
    monkeypatch.setattr(mod, "_PROBE_PATH", probe)
    monkeypatch.setattr(mod, "_probe_cache", {"mtime": None, "raw": {}})
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(mod, "_health_kalman", lambda: None)
    monkeypatch.setattr(mod, "_alloc_config_dir", lambda: str(probe.parent / "no-config"))


@pytest.fixture()
def router(tmp_path, monkeypatch):
    probe = tmp_path / "provider_probe.json"
    clock = [1_000_000.0]
    _wire(flat_router, probe, clock, monkeypatch)
    monkeypatch.setitem(sys.modules, "zai_proxy",
                        types.SimpleNamespace(_shadow_optimizer=None))
    monkeypatch.setenv("HERMES_ALLOCATION_CONFIG_DIR", str(tmp_path / "no-config"))
    return probe, clock


def _row(ts: float, *, gen_dead: bool, gen_ts: float) -> dict:
    return {
        "ts": ts, "ok": True, "healthy": not gen_dead,
        "failure_streak": 0, "gen_ok": not gen_dead,
        "gen_dead": gen_dead, "gen_fail_streak": 573 if gen_dead else 0,
        "gen_ts": gen_ts,
    }


def test_fresh_generation_latch_still_benches_the_lane(router):
    """The guard must not disable the latch it exists to bound."""
    probe, clock = router
    probe.write_text(json.dumps({LANE: _row(clock[0], gen_dead=True, gen_ts=clock[0])}))
    assert flat_router._probe_says_unhealthy(LANE) is True


def test_generation_latch_expires_while_cheap_ticks_keep_the_row_fresh(router):
    """THE regression: 1,884 DeepSeek calls in 2h behind a latch that never aged."""
    probe, clock = router
    # A deep tick latched the lane dead ...
    probe.write_text(json.dumps({LANE: _row(clock[0], gen_dead=True, gen_ts=clock[0])}))
    assert flat_router._probe_says_unhealthy(LANE) is True

    # ... then cheap ticks kept rewriting the row (so `ts` stays current) while no
    # deep tick refreshed the generation evidence. Row fresh, evidence stale.
    for i in range(1, 6):
        clock[0] += 120
        probe.write_text(json.dumps({LANE: _row(clock[0], gen_dead=True, gen_ts=1_000_000.0)}))

    # Still inside the generation window: keep benching (correct).
    assert clock[0] - 1_000_000.0 < flat_router._GEN_MAX_AGE_S
    assert flat_router._probe_says_unhealthy(LANE) is True

    # Past it, with the row STILL fresh: the stale verdict must not hold.
    clock[0] = 1_000_000.0 + flat_router._GEN_MAX_AGE_S + 1
    probe.write_text(json.dumps({LANE: _row(clock[0], gen_dead=True, gen_ts=1_000_000.0)}))
    assert flat_router._probe_says_unhealthy(LANE) is False, (
        "a generation latch outlived its own evidence while cheap ticks kept the "
        "row fresh — the 2026-11-30 +inf regression"
    )


def test_lane_reprices_after_the_latch_expires(router):
    """End to end: the price must come back down, not just the health flag."""
    probe, clock = router
    probe.write_text(json.dumps({LANE: _row(clock[0], gen_dead=True, gen_ts=clock[0])}))
    assert flat_router._is_provider_healthy(LANE) is False

    clock[0] = 1_000_000.0 + flat_router._GEN_MAX_AGE_S + 1
    probe.write_text(json.dumps({LANE: _row(clock[0], gen_dead=True, gen_ts=1_000_000.0)}))
    assert flat_router._is_provider_healthy(LANE) is True
