#!/usr/bin/env python3
"""Tests for scripts/engine/router_queue.py (pr/dispatch-offload-queue)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "engine"))

import router_queue as rq  # type: ignore


class _Cand:
    def __init__(self, name, cost):
        self.name = name
        self.effective_cost = cost


def _cfg(**over):
    base = dict(rq.DEFAULTS)
    base.update(over)
    return base


def test_congestion_mult_empty_is_one(monkeypatch):
    monkeypatch.setattr(rq, "_cfg", lambda: _cfg())
    rq._depth = 0
    assert rq.congestion_mult() == 1.0


def test_congestion_mult_rises_with_depth(monkeypatch):
    monkeypatch.setattr(rq, "_cfg", lambda: _cfg(max_queue_depth=10,
                                                 congestion={"enabled": True, "gain": 2.0, "ceiling": 8.0}))
    rq._depth = 5
    assert rq.congestion_mult() == 2.0     # 1 + 2*(5/10)
    rq._depth = 10
    assert rq.congestion_mult() == 3.0     # 1 + 2*(1.0)
    rq._depth = 0
    assert rq.congestion_mult() == 1.0


def test_congestion_mult_bounded_by_ceiling(monkeypatch):
    monkeypatch.setattr(rq, "_cfg", lambda: _cfg(max_queue_depth=1,
                                                 congestion={"enabled": True, "gain": 99.0, "ceiling": 8.0}))
    rq._depth = 1
    assert rq.congestion_mult() == 8.0


def test_congestion_disabled_is_one(monkeypatch):
    monkeypatch.setattr(rq, "_cfg", lambda: _cfg(congestion={"enabled": False}))
    rq._depth = 99
    assert rq.congestion_mult() == 1.0


def test_acquire_release_and_depth_cap(monkeypatch):
    monkeypatch.setattr(rq, "_cfg", lambda: _cfg(max_queue_depth=2))
    rq._depth = 0
    assert rq.try_acquire() is True
    assert rq.try_acquire() is True
    assert rq.depth() == 2
    assert rq.try_acquire() is False      # over the cap → serve direct
    rq.release(); rq.release()
    assert rq.depth() == 0


def test_is_deliverable_ignores_fallback_and_inf():
    assert rq._is_deliverable([_Cand("fallback", 0.0)]) is False
    assert rq._is_deliverable([_Cand("deepseek", float("inf"))]) is False
    assert rq._is_deliverable([_Cand("deepseek", 0.05)]) is True


def test_wait_for_deliverable_returns_after_recovery(monkeypatch):
    monkeypatch.setattr(rq, "_cfg", lambda: _cfg(max_queue_depth=50, max_wait_s=100,
                                                 backoff_s=0.0, apply_to_caller_class=["internal"]))
    rq._depth = 0
    calls = {"n": 0}

    def _select(model=None, caller_class="internal"):
        calls["n"] += 1
        return [_Cand("deepseek", 0.05)] if calls["n"] >= 3 else [_Cand("deepseek", float("inf"))]

    out = rq.wait_for_deliverable(_select, model="deepseek/deepseek-flash", sleep_fn=lambda s: None)
    assert out and out[0].effective_cost == 0.05
    assert calls["n"] == 3
    assert rq.depth() == 0                # released


def test_wait_for_deliverable_times_out_and_releases(monkeypatch):
    monkeypatch.setattr(rq, "_cfg", lambda: _cfg(max_queue_depth=50, max_wait_s=0.0,
                                                 backoff_s=0.0, apply_to_caller_class=["internal"]))
    rq._depth = 0
    clock = {"t": 0.0}

    def _now():
        clock["t"] += 0.6
        return clock["t"]

    out = rq.wait_for_deliverable(lambda **k: [_Cand("deepseek", float("inf"))],
                                  model="m", sleep_fn=lambda s: None, now_fn=_now)
    assert out is None
    assert rq.depth() == 0


def test_wait_for_deliverable_skips_non_queued_class(monkeypatch):
    monkeypatch.setattr(rq, "_cfg", lambda: _cfg(apply_to_caller_class=["internal"]))
    rq._depth = 0
    out = rq.wait_for_deliverable(lambda **k: [_Cand("x", 0.1)], model="m", caller_class="sold")
    assert out is None
