#!/usr/bin/env python3
"""Subscription lanes must price from their LIVE quota window, not a stale seed.

WHY THESE EXIST. Measured 2026-11-12: ``state/fleet/lane_capacity.json`` carried
ollama_cloud at ``used=500000000, remaining=0`` — a snapshot from 2026-09-27 —
while the live proxy reported a real weekly window at 58.3% with 208.4M tokens
left. The router believed the seed, so every included lane read as empty:

    remaining_frac=0.0  has_headroom=False

The consequence was not theoretical. With the subscription priced out, the market
sent **6,657 calls and $41.86 to paid deepseek-direct in 7 days** for
``deepseek/deepseek-flash`` — a model ollama serves on a subscription we had
already paid for. The operator's question ("our deepseek balance gets used up
quickly — are we routing there that could go through ollama?") was exactly this.

The fix is precedence: for a subscription tier (``quota``/``included``/``flat``),
a live quota window REPLACES the static seed before depletion is computed. This
mirrors the rule the ``quota`` tier already had and extends it to the included
and flat lanes that were left out.

Run:  python3 -m pytest tests/test_subscription_live_capacity.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

spec = importlib.util.spec_from_file_location("fr_sub", ENGINE / "flat_router.py")
fr = importlib.util.module_from_spec(spec)
sys.modules["fr_sub"] = fr
spec.loader.exec_module(fr)


STALE_SEED = {
    "kind": "subscription", "window": "weekly", "capacity_unit": "tokens",
    "included": 500_000_000, "used": 500_000_000, "remaining": 0,
    "reset": None, "burn_rate": None,
}

LIVE_WINDOW = {
    "kind": "subscription", "window": "weekly", "capacity_unit": "tokens",
    "included": 500_000_000, "used": 291_600_000, "remaining": 208_400_000,
    "reset": None, "burn_rate": None,
}


@pytest.fixture
def sub_lane(monkeypatch):
    """A subscription lane whose static seed says 'empty'."""
    monkeypatch.setitem(fr.PROVIDER_TIER, "test_sub", "included")
    monkeypatch.setitem(fr.PROVIDER_MODELS, "test_sub", {"some/model"})
    monkeypatch.setattr(fr, "_lane_capacity", lambda n: dict(STALE_SEED) if n == "test_sub" else {})
    monkeypatch.setattr(fr, "_policy_knobs", lambda: {})
    return "test_sub"


def test_stale_seed_alone_would_deplete_the_lane(sub_lane):
    """Control: without a live window the stale seed reads as empty."""
    assert fr._lane_remaining_frac(dict(STALE_SEED)) == 0.0


def test_live_window_replaces_the_stale_seed_for_an_included_lane(sub_lane, monkeypatch):
    monkeypatch.setattr(fr, "_live_quota_capacity", lambda n: dict(LIVE_WINDOW) if n == "test_sub" else None)
    # 41.68% used → headroom is real, so the lane must not read as depleted.
    assert fr._lane_has_headroom(sub_lane) is True, (
        "an included lane with a live window showing headroom must not be "
        "priced out by a rolled-away static seed")


def test_live_window_replaces_the_stale_seed_for_a_quota_lane(monkeypatch):
    """The rule the quota tier already had — pinned so it is not regressed."""
    monkeypatch.setitem(fr.PROVIDER_TIER, "test_quota", "quota")
    monkeypatch.setattr(fr, "_lane_capacity", lambda n: dict(STALE_SEED))
    monkeypatch.setattr(fr, "_live_quota_capacity", lambda n: dict(LIVE_WINDOW))
    monkeypatch.setattr(fr, "_policy_knobs", lambda: {})
    assert fr._lane_has_headroom("test_quota") is True


def test_paygo_lane_is_unaffected(sub_lane, monkeypatch):
    """A per-token lane has no included pool: live-window substitution is inert."""
    monkeypatch.setitem(fr.PROVIDER_TIER, "test_paygo", "per_token")
    monkeypatch.setattr(fr, "_lane_capacity", lambda n: {"kind": "paygo"})
    called = {"n": 0}

    def _boom(n):
        called["n"] += 1
        return dict(LIVE_WINDOW)

    monkeypatch.setattr(fr, "_live_quota_capacity", _boom)
    assert fr._depletion_mult("test_paygo") == 1.0
    assert called["n"] == 0, "paygo lanes must not consult the quota cache at all"


def test_no_live_window_falls_back_to_the_seed(sub_lane, monkeypatch):
    monkeypatch.setattr(fr, "_live_quota_capacity", lambda n: None)
    assert fr._lane_has_headroom(sub_lane) is False


def test_the_shipped_capacity_file_is_not_a_stale_zero_for_a_live_lane():
    """Config guard for the actual file, not just the code path.

    If a lane's seed claims 100% used, it must carry a ``measured_at`` and the
    evidence that justified it — otherwise the next reader cannot tell a real
    exhaustion from a snapshot that outlived its window.
    """
    p = ROOT / "state" / "fleet" / "lane_capacity.json"
    if not p.is_file():
        pytest.skip("lane_capacity.json not present")
    lanes = json.loads(p.read_text()).get("lanes") or {}
    for name, cap in lanes.items():
        if cap.get("kind") != "subscription":
            continue
        remaining = cap.get("remaining")
        if remaining not in (0, 0.0):
            continue
        assert cap.get("measured_at") or cap.get("_evidence"), (
            f"{name}: seed claims 0 remaining with no measured_at/_evidence — "
            "an undated zero silently prices the lane out of every dispatch")
