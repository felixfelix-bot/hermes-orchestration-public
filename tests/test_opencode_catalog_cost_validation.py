#!/usr/bin/env python3
"""The catalog generator must fail closed on a broken cost registry."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "scripts" / "fleet" / "gen_opencode_catalog.py"


def _load():
    spec = importlib.util.spec_from_file_location("genoc_cost_validation", PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("doc", [
    None,
    [],
    {"models": {}},
    {"default_usd_per_M": -1, "models": {}},
    {"default_usd_per_M": "not-a-number", "models": {}},
    {"default_usd_per_M": 1, "models": {"x": {"usd_per_M": -1}}},
    {"default_usd_per_M": 1, "models": {"x": "bad"}},
])
def test_cost_registry_invalid_shape_fails_closed(tmp_path, monkeypatch, doc):
    gen = _load()
    p = tmp_path / "model_costs.json"
    p.write_text("not json" if doc is None else json.dumps(doc))
    monkeypatch.setattr(gen, "COSTS_PATH", p)
    with pytest.raises(gen.CostRegistryError):
        gen.cost_rates()


def test_missing_cost_registry_fails_closed(tmp_path, monkeypatch):
    gen = _load()
    monkeypatch.setattr(gen, "COSTS_PATH", tmp_path / "missing.json")
    with pytest.raises(gen.CostRegistryError):
        gen.cost_rates()


def test_valid_registry_uses_default_only_for_unlisted_models(tmp_path, monkeypatch):
    gen = _load()
    p = tmp_path / "model_costs.json"
    p.write_text(json.dumps({"default_usd_per_M": 0.4,
                             "models": {"listed": {"usd_per_M": 0.2}}}))
    monkeypatch.setattr(gen, "COSTS_PATH", p)
    costs = gen.cost_rates()
    assert gen.cost_for("listed", costs) == {"input": 0.2, "output": 0.2}
    assert gen.cost_for("unlisted", costs) == {"input": 0.4, "output": 0.4}
