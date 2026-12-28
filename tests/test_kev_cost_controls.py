#!/usr/bin/env python3
"""Cost controls for Kev classifier calls (2026-12-17)."""
from __future__ import annotations
import importlib.util, sys, yaml
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "scripts" / "fleet", ROOT / "scripts" / "engine" / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
spec = importlib.util.spec_from_file_location(
    "kev_decisions_cost_test", ROOT / "scripts" / "fleet" / "kev_decisions.py")
kd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kd)


def test_high_confidence_deterministic_skips_kev(monkeypatch):
    called = []
    monkeypatch.setattr(kd, "_deterministic", lambda card: {
        "task_class": "coding", "risk": "code", "review_required": False,
        "confidence": 0.95, "axes": {"coding": "solid"}})
    monkeypatch.setattr(kd, "decide", lambda *a, **k: called.append(1) or None)
    res = kd.classify_card({"title": "Fix parser", "body": "x" * 2000},
                           {"kev_deterministic_gate": 0.85})
    assert called == []
    assert res and res["classifier"] == "deterministic_high_conf"
    assert res["task_class"] == "coding"
    assert res["batch_eligible"] is False


def test_low_confidence_calls_kev_and_trims_body(monkeypatch):
    captured = {}
    monkeypatch.setattr(kd, "_deterministic", lambda card: {
        "task_class": "general", "risk": "docs", "review_required": False,
        "confidence": 0.20, "axes": {}})
    def fake_decide(state, questions, **kw):
        captured["state"] = state
        return None
    monkeypatch.setattr(kd, "decide", fake_decide)
    res = kd.classify_card({"title": "Ambiguous", "body": "y" * 4000},
                           {"kev_deterministic_gate": 0.85,
                            "kev_body_max_chars": 800,
                            "kev_local_enabled": False,
                            "kev_remote_enabled": True})
    assert res is None
    body = captured["state"]["card"]["body"]
    assert len(body) == 800


def test_classifier_config_enables_cost_controls():
    cfg = yaml.safe_load((ROOT / "state/fleet/classifier.yaml").read_text())
    assert cfg["kev_deterministic_gate"] >= 0.8
    assert cfg["kev_body_max_chars"] <= 1000
    assert cfg["stale_after_s"] >= 3600
    assert cfg["max_cards_per_run"] <= 100
    kb = yaml.safe_load((ROOT / "state/fleet/kev_backends.yaml").read_text())
    assert kb["ambiguous_threshold"] <= 0.05
    assert kb["premium_always_llm"] is False
