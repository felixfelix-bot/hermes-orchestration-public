#!/usr/bin/env python3
"""Tests for model-CLASS fallback (flat_router.tiers_containing /
class_fallback_models) — the 2026-10-08 "don't depend on one model id" change."""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import flat_router as fr  # noqa: E402

CFG = {"tiers": {
    "tier/coding-worker": {"candidates": [
        "deepseek/deepseek-flash", "glm-5.3", "kimi-k2.7-code"]},
    "tier/consultant": {"candidates": ["deepseek/deepseek-flash", "kimi-k3"]},
}}
BENCH = {"models": {}}


def _arm(monkeypatch, tmp_path, costs):
    monkeypatch.setattr(fr, "_tier_registry", lambda: (CFG, BENCH))
    monkeypatch.setattr(fr, "_model_passes_benchmarks", lambda m, t, b: None)
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_get_effective_cost",
                        lambda n, m, d="medium": costs.get(m, 1.0))
    monkeypatch.setattr(fr, "canonicalize_model", lambda m: m)


def test_tiers_containing(monkeypatch, tmp_path):
    _arm(monkeypatch, tmp_path, {})
    assert set(fr.tiers_containing("kimi-k2.7-code")) == {"tier/coding-worker"}
    assert set(fr.tiers_containing("deepseek/deepseek-flash")) == {
        "tier/coding-worker", "tier/consultant"}
    assert fr.tiers_containing("no-such-model") == []


def test_class_fallback_excludes_self_and_orders_cheapest(monkeypatch, tmp_path):
    _arm(monkeypatch, tmp_path, {
        "deepseek/deepseek-flash": 0.05, "glm-5.3": 0.001,
        "kimi-k2.7-code": float("inf"), "kimi-k3": 4.0})
    out = fr.class_fallback_models("kimi-k2.7-code")
    assert "kimi-k2.7-code" not in out
    assert out[0] == "glm-5.3"              # cheapest sibling first
    assert set(out) == {"glm-5.3", "deepseek/deepseek-flash"}


def test_class_fallback_kill_switch(monkeypatch, tmp_path):
    _arm(monkeypatch, tmp_path, {})
    (tmp_path / ".disable_class_fallback").write_text("")
    assert fr.class_fallback_models("kimi-k2.7-code") == []


def test_class_fallback_unknown_model_is_empty(monkeypatch, tmp_path):
    _arm(monkeypatch, tmp_path, {})
    assert fr.class_fallback_models("not-in-any-tier") == []
