#!/usr/bin/env python3
"""The spatial exemption must not resurrect an exhausted OpenAI lane.

Measured live 2026-11-03 while asking whether the Astra spatial lane works:

  codex_quota.json  ->  used_pct 100.0, is_exhausted true
  _codex_scarcity('gpt-6-astra', spatial=True)  ->  1.0        <-- defect
  POST {"model":"tier/review-spatial"}          ->  200, model "glm-4.6v"

The `spatial_exempt` branch sat ABOVE the `hard_cap` branch, so the reserved tail
priced a zero-quota lane as FREE. The router dialed it, the upstream rejected it,
and the caller was served by a different model family with nothing in the response
saying so. The visible symptom was a spatial lane that appeared to work.

The distinction that matters: a reserve buys PRIORITY inside the window. It cannot
resurrect an empty window. Exhaustion is exhaustion for every class of work.

These are pure-function tests — no network, no live router — so they run in CI.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

ROUTER = Path(__file__).resolve().parent.parent / "scripts" / "engine" / "flat_router.py"
if not ROUTER.exists():
    pytest.skip(f"flat_router.py not present at {ROUTER}", allow_module_level=True)

# Register BEFORE exec_module: flat_router uses dataclasses, and dataclasses
# resolves annotations through sys.modules[cls.__module__]. Without this the
# module imports under a name nobody registered and every @dataclass dies with
# "'NoneType' object has no attribute '__dict__'".
if "flat_router_under_test" not in sys.modules:
    spec = importlib.util.spec_from_file_location("flat_router_under_test", ROUTER)
    assert spec and spec.loader
    _mod = importlib.util.module_from_spec(spec)
    sys.modules["flat_router_under_test"] = _mod
    spec.loader.exec_module(_mod)
fr = sys.modules["flat_router_under_test"]

KNOBS = {
    "enabled": True,
    "price_skew": 1.5,
    "quota_backoff": {"enabled": True, "start": 0.3, "gain": 40.0,
                      "exponent": 2.0, "ceiling": 1e6},
    "hard_cap": 0.95,
    "reserve_pct": 30.0,
    "spatial_exempt": True,
}


@pytest.fixture()
def knobs(monkeypatch):
    monkeypatch.setattr(fr, "_codex_knobs", lambda: dict(KNOBS))
    # the kill switch is a file on disk; make its absence explicit
    real_exists = os.path.exists
    monkeypatch.setattr(
        fr.os.path, "exists",
        lambda p: False if "disable_codex_price_backoff" in str(p) else real_exists(p))


def test_spatial_cannot_use_a_lane_at_hard_cap(knobs, monkeypatch):
    """THE DEFECT. At >= hard_cap, a spatial request must price to +inf.

    Regression guard: with the exemption above the cap check this returned 1.0,
    which is how a drained lane got dialed and then silently substituted.
    """
    monkeypatch.setattr(fr, "_codex_used_frac", lambda: 1.0)
    assert fr._codex_scarcity("gpt-6-astra", spatial=True) == float("inf")


def test_spatial_cannot_use_a_lane_exactly_at_the_cap(knobs, monkeypatch):
    """Boundary: `>= hard_cap` means AT the cap is exhausted too (0.95)."""
    monkeypatch.setattr(fr, "_codex_used_frac", lambda: 0.95)
    assert fr._codex_scarcity("gpt-6-astra", spatial=True) == float("inf")


def test_non_spatial_pin_also_blocks_at_the_cap(knobs, monkeypatch):
    """Control: the non-spatial path already behaved; keep it that way."""
    monkeypatch.setattr(fr, "_codex_used_frac", lambda: 1.0)
    assert fr._codex_scarcity("gpt-6-astra", spatial=False) == float("inf")


def test_spatial_reserve_still_works_below_the_cap(knobs, monkeypatch):
    """The fix must NOT remove the reservation — that is its purpose.

    Above quota_backoff.start (0.3) and below hard_cap (0.95), a spatial request
    is free while the same request without the exemption is priced up.
    """
    monkeypatch.setattr(fr, "_codex_used_frac", lambda: 0.5)
    spatial = fr._codex_scarcity("gpt-6-astra", spatial=True)
    non_spatial = fr._codex_scarcity("gpt-6-astra", spatial=False)
    assert spatial == 1.0, f"spatial reserve stopped working below the cap: {spatial}"
    assert non_spatial > spatial, (
        f"non-spatial pin ({non_spatial}) must cost more than the reserved "
        f"spatial path ({spatial})")


def test_plentiful_window_prices_the_lane_cheaply(knobs, monkeypatch):
    """Below quota_backoff.start nothing is scarce; the lane stays priced normally."""
    monkeypatch.setattr(fr, "_codex_used_frac", lambda: 0.1)
    v = fr._codex_scarcity("gpt-6-astra", spatial=False)
    assert v != float("inf") and v > 0, v


def test_unknown_usage_does_not_block(knobs, monkeypatch):
    """No data must not fail closed on a lane that may be fine."""
    monkeypatch.setattr(fr, "_codex_used_frac", lambda: None)
    assert fr._codex_scarcity("gpt-6-astra", spatial=False) == 1.0


def test_declared_models_include_astra():
    """If no lane declares the slug the spatial tiers pin, every request 503s with
    'no lane declares this model' — a configuration fault, not exhaustion."""
    assert "gpt-6-astra" in fr.declared_models()


def test_spatial_tiers_pin_astra_first():
    """Config intent: Astra is candidate #1, not a fallback."""
    import yaml
    tiers_path = Path.home() / ".hermes" / "bot" / "model_tiers.yaml"
    if not tiers_path.exists():
        pytest.skip("model_tiers.yaml not present on this host")
    tiers = yaml.safe_load(tiers_path.read_text())["tiers"]
    for name in ("tier/review-spatial", "tier/schematic-review", "tier/spatial-worker"):
        assert name in tiers, f"{name} missing"
        assert tiers[name]["candidates"][0] == "gpt-6-astra", \
            f"{name} does not pin astra first: {tiers[name]['candidates']}"
