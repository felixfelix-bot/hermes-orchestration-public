"""A stale/undated zero-remaining capacity seed must not pin an included lane."""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"


@pytest.fixture()
def fr():
    saved = sys.modules.get("flat_router")
    for p in (str(ENGINE), str(ENGINE / "src")):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location("flat_router", ENGINE / "flat_router.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["flat_router"] = mod
    spec.loader.exec_module(mod)
    yield mod
    if saved is None:
        sys.modules.pop("flat_router", None)
    else:
        sys.modules["flat_router"] = saved


ZERO_SEED = {
    "kind": "subscription",
    "window": "weekly",
    "included": 500_000_000,
    "used": 500_000_000,
    "remaining": 0,
    "reset": None,
    "burn_rate": None,
}


def test_undated_zero_remaining_seed_is_inadmissible(fr):
    assert fr._seed_admissible(dict(ZERO_SEED)) is False


def test_probe_dead_seed_is_inadmissible(fr):
    cap = dict(ZERO_SEED)
    cap["measured_at"] = time.time()
    cap["_probe_dead"] = True
    assert fr._seed_admissible(cap) is False


def test_fresh_dated_seed_is_admissible(fr):
    cap = dict(ZERO_SEED)
    cap["measured_at"] = time.time()
    assert fr._seed_admissible(cap) is True


def test_undated_nonzero_seed_stays_admissible(fr):
    cap = dict(ZERO_SEED)
    cap["used"] = 1_000
    cap["remaining"] = 499_999_000
    assert fr._seed_admissible(cap) is True


def test_real_ollama_seeds_are_dated_and_now_stale(fr):
    cfg = json.loads((ROOT / "state/fleet/lane_capacity.json").read_text())
    for name in ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4"):
        cap = cfg["lanes"][name]
        assert "measured_at" in cap, name
        assert fr._seed_admissible(cap) is False, (
            f"{name} stale 2026-09-27 zero-remaining seed is still admissible"
        )


# ── the included lane must be CHEAPER than the paid lanes it shadows ────────
# Operator directive 2026-11-13: "make sure ollama cloud is priced such that its
# quota gets used up before we start paying per query on providers like deepseek
# or openrouter." A stale zero-remaining seed priced the included subscription
# lane at 164x its sunk-cost floor, which inverted the market: deepseek
# ($0.05/M, real money) outranked ollama_cloud ($0.005/M, already paid for) and
# burned the DeepSeek balance while 500M included tokens sat idle.
def test_included_lane_prices_below_every_paid_lane(fr, monkeypatch, tmp_path):
    import shutil

    cfgdir = tmp_path / "cfg"
    cfgdir.mkdir()
    for name in ("lane_capacity.json", "lane_model_coverage.json",
                 "allocation_policy.json", "model_rates.json"):
        src = ROOT / "state" / "fleet" / name
        if src.exists():
            shutil.copy(src, cfgdir / name)
    monkeypatch.setenv("HERMES_ALLOCATION_CONFIG_DIR", str(cfgdir))
    fr._alloc_cache.clear()

    # The stale seed must not deplete an included lane.
    assert fr._depletion_mult("ollama_cloud") == 1.0, (
        "a rolled-away zero-remaining seed is depleting the included lane"
    )

    costs = {c.name: c.effective_cost
             for c in fr.select_provider("deepseek/deepseek-flash", task_type="coding")}
    assert "ollama_cloud" in costs and "deepseek" in costs
    assert costs["ollama_cloud"] < costs["deepseek"], (
        f"included lane (${costs['ollama_cloud']:.4f}/M) is priced at or above the "
        f"pay-per-token lane (${costs['deepseek']:.4f}/M): the subscription quota "
        f"will not be spent first"
    )
