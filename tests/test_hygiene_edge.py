#!/usr/bin/env python3
"""§34: nightly hygiene dispatcher + edge-trigger gate."""
from __future__ import annotations

import sys
from pathlib import Path

FLEET = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))

import hygiene_dispatch as hd  # noqa: E402
import edge_trigger as et  # noqa: E402


def test_due_respects_offset_and_interval():
    steps = {"a": {"interval_h": 24, "offset_min": 10, "cmd": "a.sh"}}
    ws = 1000.0
    # 5 min in → before offset → not due
    assert hd.due_steps(steps, {}, ws + 5 * 60, window_start=ws) == []
    # 15 min in, never run → due
    assert hd.due_steps(steps, {}, ws + 15 * 60, window_start=ws) == ["a"]
    # ran 1h ago, 6h into window → not due (< 24h)
    st = {"a": {"last_run": ws + 15 * 60}}
    assert hd.due_steps(steps, st, ws + 6 * 3600, window_start=ws) == []
    # 25h later → due again
    assert hd.due_steps(steps, st, ws + 25 * 3600, window_start=ws) == ["a"]


def test_pressure_gate_skips(tmp_path):
    class P:
        @staticmethod
        def evaluate():
            return {"level": "critical"}

    class POk:
        @staticmethod
        def evaluate():
            return {"level": "ok"}

    steps = {"a": {"interval_h": 1, "offset_min": 0, "cmd": "true"}}
    ws = 0.0
    r = hd.run(window_start=ws, now=10 * 3600.0, steps=steps,
               state_path=tmp_path / "s.json", pressure_mod=P())
    assert r["skipped"] == "pressure"
    r2 = hd.run(window_start=ws, now=10 * 3600.0, steps=steps,
                state_path=tmp_path / "s.json", dry_run=True, pressure_mod=POk())
    assert "a" in r2["due"]


def test_edge_trigger_first_observe_then_change(tmp_path):
    p = tmp_path / "e.json"
    assert et.changed("k", False, state_path=p, now=1.0) is False   # seed
    assert et.changed("k", False, state_path=p, now=2.0) is False   # same
    assert et.changed("k", True, state_path=p, now=3.0) is True     # edge
    assert et.changed("k", True, state_path=p, now=4.0) is False


def test_edge_trigger_initial_and_cooldown(tmp_path):
    p = tmp_path / "e.json"
    assert et.changed("k", 1, state_path=p, now=1.0, initial=True) is True
    assert et.changed("k", 2, state_path=p, now=1.0 + 5, cooldown_s=60.0) is False
    assert et.changed("k", 2, state_path=p, now=1.0 + 120) is True
