#!/usr/bin/env python3
"""Unit tests for fleet_load_imbalance pure logic (§13).

Run: python3 -m pytest scripts/fleet/test_fleet_load_imbalance.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fli = _load("fleet_load_imbalance")


def _node(name, load, role="worker", mem=4000, workers=0, cap=4, headroom=0.5,
          age=10):
    return {"node": name, "role": role, "load1_per_cpu": load,
            "mem_available_mb": mem, "workers": workers, "fleet_cap": cap,
            "headroom_score": headroom, "age_s": age}


def test_analyze_none_when_balanced():
    assert fli.analyze([_node("a", 0.8), _node("b", 1.0)], now=1000.0) is None


def test_analyze_fires_on_skew():
    facts = fli.analyze([_node("node-a", 8.21, role="canary"),
                         _node("node-b", 0.24, role="stable")], now=1000.0)
    assert facts is not None
    assert facts["hot"] == "node-a" and facts["cold"] == "node-b"
    assert facts["ratio"] == 16.42  # 8.21 / max(0.24, 0.25)
    assert facts["hot_load"] == 8.21


def test_analyze_ignores_stale_nodes():
    nodes = [_node("node-a", 8.21, age=9999), _node("node-b", 0.2),
             _node("nx", 0.3)]
    assert fli.analyze(nodes, now=1000.0) is None
    facts = fli.analyze([_node("node-a", 8.21), _node("node-b", 0.2),
                         _node("dead", 9.0, age=9999)], now=1000.0)
    assert facts is not None and facts["stale"][0]["node"] == "dead"


def test_analyze_requires_absolute_threshold():
    assert fli.analyze([_node("a", 1.5), _node("b", 0.05)], now=0) is None


def test_analyze_requires_spread():
    # ratio passes when threshold lowered, but spread (0.8) is below 1.0.
    assert fli.analyze([_node("a", 2.2), _node("b", 1.4)], now=0,
                       ratio_th=1.0, abs_th=2.0, spread_th=1.0) is None


def test_analyze_single_node_never_fires():
    assert fli.analyze([_node("a", 99.0)], now=0) is None


def test_evaluate_sustains_then_fires_then_cools_down():
    facts = fli.analyze([_node("node-a", 8.21), _node("node-b", 0.24)], now=0)
    state: dict = {}
    d, state = fli.evaluate(state, facts, now=1000.0, sustain=2)
    assert d == "sustain"
    d, state = fli.evaluate(state, facts, now=1300.0, sustain=2)
    assert d == "fire"
    d, state = fli.evaluate(state, facts, now=1400.0, sustain=2)
    assert d == "cooldown"


def test_evaluate_escalation_overrides_cooldown():
    facts = fli.analyze([_node("node-a", 8.21), _node("node-b", 0.24)], now=0)
    state: dict = {}
    fli.evaluate(state, facts, now=1000.0, sustain=1)
    state["last_ratio"] = 2.0  # a big jump re-fires inside the cooldown window
    d, state = fli.evaluate(state, facts, now=1100.0, sustain=1)
    assert d == "fire"


def test_evaluate_clears_when_balanced():
    state = {"bad_streak": 3}
    d, state = fli.evaluate(state, None, now=2000.0)
    assert d == "clear" and state["bad_streak"] == 0


def test_render_card_lists_nodes_and_ratio():
    facts = fli.analyze([_node("node-a", 8.21, role="canary", mem=1001,
                               workers=1),
                         _node("node-b", 0.24, role="stable", mem=4229)],
                        now=0)
    card = fli.render_card(facts, consultant_task="t_abc")
    assert "node-a" in card and "node-b" in card
    assert "16.42x" in card
    assert "t_abc" in card


def test_render_critical_is_short_and_single_line():
    facts = fli.analyze([_node("node-a", 8.21), _node("node-b", 0.24)], now=0)
    line = fli.render_critical(facts)
    assert "\n" not in line.strip() and "node-a" in line


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
