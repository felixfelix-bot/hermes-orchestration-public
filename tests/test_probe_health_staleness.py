#!/usr/bin/env python3
"""A stale probe row must never pin a lane's price in the long-lived router.

t_a70a53ba, live 2026-10-26 00:06 CET: the running proxy priced all three
ollama lanes ``+inf`` while a fresh import of the SAME deployed blob priced
them finite. The probe file was older than ``_PROBE_MAX_AGE_S`` (900 s), so a
fresh import dropped the rows as stale (optimistic health), but the router's
``_probe_cache`` had been populated while those rows were still fresh and its
cache hit was keyed on *mtime only* — "if mtime == cache mtime: return cached
providers". When the probe stops writing (cron paused, box asleep, script
crash) the mtime never moves again, so the last-seen unhealthy row is replayed
forever and the lane stays ``+inf`` for the whole life of the process.

The fix: cache the RAW rows by mtime, and re-apply the age filter on every
call. This test drives the exact divergence: a long-lived module keeps a row
cached past its TTL, a freshly imported module of the same file drops it, and
the two must agree on the price.
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))

import flat_router  # noqa: E402

LANE = "ollama_cloud_2"
MODEL = "gemma4:31b"


def _fresh_module(name: str):
    """A second, independent import of the same flat_router source file."""
    spec = importlib.util.spec_from_file_location(name, ENG / "flat_router.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _wire(mod, probe: Path, clock, monkeypatch) -> None:
    """Point *mod* at a temp probe file + fake clock. All mutations are undone."""
    monkeypatch.setattr(mod, "_PROBE_PATH", probe)
    monkeypatch.setattr(mod, "_probe_cache", {"mtime": None, "raw": {}})
    monkeypatch.setattr(mod, "time", types.SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(mod, "_health_kalman", lambda: None)
    monkeypatch.setattr(mod, "_alloc_config_dir", lambda: str(probe.parent / "no-config"))


@pytest.fixture()
def isolated_router(tmp_path, monkeypatch):
    """Point the shared module at a temp probe file and an empty alloc config."""
    probe = tmp_path / "provider_probe.json"
    clock = [1_000_000.0]
    _wire(flat_router, probe, clock, monkeypatch)
    # _get_effective_cost imports zai_proxy; a stub keeps the shadow branch inert.
    monkeypatch.setitem(sys.modules, "zai_proxy",
                        types.SimpleNamespace(_shadow_optimizer=None))
    monkeypatch.setenv("HERMES_ALLOCATION_CONFIG_DIR", str(tmp_path / "no-config"))
    return probe, clock


def _write_probe(probe: Path, row: dict) -> None:
    probe.write_text(json.dumps({LANE: row}))


def test_stale_probe_row_must_not_pin_health_after_ttl(isolated_router):
    probe, clock = isolated_router
    _write_probe(probe, {"ts": clock[0], "ok": True, "healthy": False,
                         "failure_streak": 0, "gen_dead": True})
    # Fresh row: the lane is (correctly) priced out.
    assert flat_router._probe_says_unhealthy(LANE) is True
    # The probe stops writing; no mtime change, just time passing.
    clock[0] += flat_router._PROBE_MAX_AGE_S + 1
    assert flat_router._probe_says_unhealthy(LANE) is False, (
        "a probe row older than _PROBE_MAX_AGE_S stayed pinned in the long-lived "
        "process — the t_a70a53ba divergence")


def test_live_price_equals_fresh_import_price_after_probe_goes_stale(isolated_router,
                                                                    monkeypatch):
    probe, clock = isolated_router
    _write_probe(probe, {"ts": clock[0], "ok": True, "healthy": False,
                         "failure_streak": 0, "gen_dead": True})

    # Long-lived router ingests the row while it is fresh.
    live_first = flat_router._get_effective_cost(LANE, MODEL)
    assert live_first == math.inf, "a fresh unhealthy probe row should price +inf"

    # Probe dies. Same file, same mtime, TTL elapses.
    clock[0] += flat_router._PROBE_MAX_AGE_S + 1

    fresh = _fresh_module("flat_router_fresh_probe_staleness")
    _wire(fresh, probe, clock, monkeypatch)

    live_after = flat_router._get_effective_cost(LANE, MODEL)
    fresh_after = fresh._get_effective_cost(LANE, MODEL)

    assert math.isfinite(fresh_after), (
        "a fresh import must drop the stale row and price the lane finite")
    assert live_after == fresh_after, (
        "live price diverged from a fresh import of the same code and file "
        f"(live={live_after!r}, fresh={fresh_after!r}) — the stale probe row was "
        "pinned in the long-lived process (t_a70a53ba)")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
