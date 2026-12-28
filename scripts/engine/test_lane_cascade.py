#!/usr/bin/env python3
"""Unit tests for lane_cascade — provider-lane cascade with ollama_cloud lane.

Tests the pure routing logic that decides which provider lane to try first
when z.ai keys are exhausted. The key invariant: ollama_cloud (flat-rate,
$0/token) must be tried BEFORE PAYGO providers (ppq/openrouter) so traffic
flows through the healthy idle quota lane instead of burning pay-as-you-go
dollars.

Run:
  python3 -m pytest scripts/engine/test_lane_cascade.py -q
or standalone:
  python3 scripts/engine/test_lane_cascade.py
"""
from __future__ import annotations

import importlib.util
import time as _time
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Far-future timestamp for "stay unhealthy" in tests
_FAR_FUTURE = _time.time() + 3600


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lc = _load("lane_cascade")


# ── Lane ordering ────────────────────────────────────────────────────────────

def test_ollama_cloud_is_before_ppq():
    """ollama_cloud lane must appear before ppq in the cascade."""
    order = lc.cascade_order()
    assert "ollama_cloud" in order
    assert "ppq" in order
    assert order.index("ollama_cloud") < order.index("ppq")


def test_ollama_cloud_is_before_openrouter():
    """ollama_cloud lane must appear before openrouter in the cascade."""
    order = lc.cascade_order()
    assert "ollama_cloud" in order
    assert "openrouter" in order
    assert order.index("ollama_cloud") < order.index("openrouter")


def test_ollama_cloud_is_first_external_lane():
    """When z.ai keys are exhausted, ollama_cloud must be the first external
    lane tried — not ppq, not openrouter."""
    order = lc.cascade_order()
    external = [l for l in order if l not in ("ours", "friend")]
    assert external[0] == "ollama_cloud"


# ── Lane health tracking ─────────────────────────────────────────────────────

def test_lane_default_healthy():
    """A lane with no health record should be considered healthy (usable)."""
    health = lc.LaneHealthTracker()
    assert health.is_healthy("ollama_cloud") is True


def test_mark_unhealthy_then_recover():
    """After marking a lane unhealthy, it should be skipped until retry_after."""
    health = lc.LaneHealthTracker()
    health.mark_unhealthy("ollama_cloud", retry_after=_FAR_FUTURE)
    assert health.is_healthy("ollama_cloud") is False


def test_mark_unhealthy_recovers_after_retry():
    """After retry_after time passes, lane should be healthy again."""
    health = lc.LaneHealthTracker()
    health.mark_unhealthy("ollama_cloud", retry_after=0)
    assert health.is_healthy("ollama_cloud") is True


def test_mark_healthy_explicit():
    """Marking a lane healthy should clear any unhealthy state."""
    health = lc.LaneHealthTracker()
    health.mark_unhealthy("ollama_cloud", retry_after=_FAR_FUTURE)
    health.mark_healthy("ollama_cloud")
    assert health.is_healthy("ollama_cloud") is True


# ── Cascade selection ────────────────────────────────────────────────────────

def test_select_external_lanes_filters_unhealthy():
    """Unhealthy lanes should be excluded from the selected cascade."""
    health = lc.LaneHealthTracker()
    health.mark_unhealthy("ppq", retry_after=_FAR_FUTURE)
    lanes = lc.select_external_lanes(health)
    assert "ppq" not in lanes
    assert "ollama_cloud" in lanes


def test_select_external_lanes_preserves_order():
    """Healthy lanes should be returned in cascade order."""
    health = lc.LaneHealthTracker()
    lanes = lc.select_external_lanes(health)
    assert lanes[0] == "ollama_cloud"


def test_select_external_lanes_empty_when_all_unhealthy():
    """If all external lanes are unhealthy, return empty list."""
    health = lc.LaneHealthTracker()
    for lane in lc.EXTERNAL_LANE_NAMES:
        health.mark_unhealthy(lane, retry_after=_FAR_FUTURE)
    lanes = lc.select_external_lanes(health)
    assert lanes == []


# ── Lane config ──────────────────────────────────────────────────────────────

def test_ollama_cloud_lane_config_exists():
    """ollama_cloud lane must have a config entry with base_url."""
    assert "ollama_cloud" in lc.LANE_CONFIGS
    cfg = lc.LANE_CONFIGS["ollama_cloud"]
    assert "base_url" in cfg
    assert cfg["base_url"] == "https://ollama.com/v1"


def test_ollama_cloud_is_free_lane():
    """ollama_cloud must be marked as a free/flat-rate lane."""
    cfg = lc.LANE_CONFIGS["ollama_cloud"]
    assert cfg.get("is_free") is True
    assert cfg.get("cost_per_1m") == 0.0


def test_ppq_is_not_free_lane():
    """ppq must not be marked as free (it's PAYGO)."""
    cfg = lc.LANE_CONFIGS["ppq"]
    assert cfg.get("is_free") is not True


def test_ollama_only_models_set_exists():
    """The ollama-only models set must exist and be non-empty."""
    assert hasattr(lc, "OLLAMA_ONLY_MODELS")
    assert len(lc.OLLAMA_ONLY_MODELS) > 0


def test_is_ollama_only_model():
    """Models in the ollama-only set should be detected correctly."""
    assert lc.is_ollama_only_model("kimi-k2.7-code") is True
    assert lc.is_ollama_only_model("gpt-oss:120b") is True
    assert lc.is_ollama_only_model("glm-5.2") is False


# ── Lane priority invariant ──────────────────────────────────────────────────

def test_free_lanes_before_paid_in_cascade():
    """All free/flat-rate lanes must appear before any paid lane in the cascade."""
    order = lc.cascade_order()
    external = [l for l in order if l not in ("ours", "friend")]
    first_paid_idx = None
    last_free_idx = -1
    for i, lane in enumerate(external):
        cfg = lc.LANE_CONFIGS.get(lane, {})
        if cfg.get("is_free"):
            last_free_idx = i
        elif first_paid_idx is None:
            first_paid_idx = i
    if first_paid_idx is not None and last_free_idx >= 0:
        assert last_free_idx < first_paid_idx, \
            f"free lanes must precede paid: last_free={last_free_idx} first_paid={first_paid_idx}"


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as exc:
                failed += 1; print("FAIL", name, exc)
    sys.exit(1 if failed else 0)