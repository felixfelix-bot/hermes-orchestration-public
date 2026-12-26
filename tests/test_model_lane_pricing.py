"""Model-scoped, (lane, model)-keyed pricing.

The router must not price two models on one lane with a single provider-level
Kalman rate, and the same model must be able to carry a different rate on a
different lane. 2026-10-26 operator directive.
"""
from __future__ import annotations

import importlib.util
import sys
import types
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


def _write_rates(tmp_path: Path, lanes: dict) -> Path:
    p = tmp_path / "model_rates.json"
    import json
    p.write_text(json.dumps({"version": 1, "lanes": lanes}))
    return p


def test_same_model_can_have_a_different_price_per_lane(fr, tmp_path, monkeypatch):
    p = _write_rates(tmp_path, {
        "lane_a": {"m/one": {"input": 1.0, "output": 1.0}},
        "lane_b": {"m/one": {"input": 10.0, "output": 10.0}},
    })
    monkeypatch.setattr(fr, "_MODEL_RATES_PATH", p)
    fr._MODEL_RATES_CACHE = {"mtime": 0.0, "data": None}
    a = fr._model_rate_blended("lane_a", "m/one")
    b = fr._model_rate_blended("lane_b", "m/one")
    assert a is not None and b is not None
    assert b > a * 5, (a, b)


def test_two_models_on_one_lane_have_distinct_prices(fr, tmp_path, monkeypatch):
    p = _write_rates(tmp_path, {
        "lane_a": {
            "m/cheap": {"input": 0.05, "output": 0.10},
            "m/dear": {"input": 5.0, "output": 10.0},
        },
    })
    monkeypatch.setattr(fr, "_MODEL_RATES_PATH", p)
    fr._MODEL_RATES_CACHE = {"mtime": 0.0, "data": None}
    cheap = fr._model_rate_blended("lane_a", "m/cheap")
    dear = fr._model_rate_blended("lane_a", "m/dear")
    assert cheap is not None and dear is not None
    assert dear > cheap * 10, (cheap, dear)


def test_real_table_prices_1214_and_1017_below_the_catalog_card(fr, monkeypatch):
    monkeypatch.setattr(fr, "_MODEL_RATES_PATH", ROOT / "state/fleet/model_rates.json")
    fr._MODEL_RATES_CACHE = {"mtime": 0.0, "data": None}
    n1214 = fr._model_rate_blended("openrouter", "deepseek/deepseek-v4.1-flash-1214")
    n1017 = fr._model_rate_blended("openrouter", "deepseek/deepseek-v4.1-flash-1017")
    assert n1214 is not None and n1017 is not None
    # Both rows track the same live pinned InferenceNet card (2026-12-15) and
    # neither uses the model's catalog listing.
    assert n1214 == pytest.approx(n1017), (n1214, n1017)
    assert n1214 < 0.30, n1214


def test_1214_live_on_openrouter_and_ollama_staged_on_unfunded_lanes(fr, monkeypatch):
    monkeypatch.setattr(fr, "_MODEL_RATES_PATH", ROOT / "state/fleet/model_rates.json")
    fr._MODEL_RATES_CACHE = {"mtime": 0.0, "data": None}
    m1214 = "deepseek/deepseek-v4.1-flash-1214"
    assert fr.canonicalize_model(m1214) == m1214
    # 2026-12-15: guardrail now allows the canonical 1214 slug -> available.
    assert fr._model_rate_available("openrouter", m1214) is True
    assert fr._model_rate_available("deepinfra", m1214) is False
    assert fr._model_rate_available("ppq", m1214) is False
    assert m1214 in fr.PROVIDER_MODELS["ollama_cloud"]
    # Declared on included lanes -> deliverable, not staged.
    assert fr.model_is_staged(m1214) is False


def test_1214_never_aliases_to_1017_or_base_flash(fr):
    m1214 = "deepseek/deepseek-v4.1-flash-1214"
    for spelling in (m1214, "deepseek-v4.1-flash-1214"):
        assert fr.canonicalize_model(spelling) == m1214
    assert fr.canonicalize_model("deepseek/deepseek-v4.1-flash-1017") == \
        "deepseek/deepseek-v4.1-flash-1017"
    assert fr.canonicalize_model("deepseek/deepseek-v4.1-flash") == \
        "deepseek/deepseek-flash"
    assert fr.canonicalize_model(m1214) != "deepseek/deepseek-flash"


def test_1017_is_not_an_alias_of_the_base_flash(fr):
    assert fr.canonicalize_model("deepseek/deepseek-v4.1-flash-1017") == \
        "deepseek/deepseek-v4.1-flash-1017"
    assert fr.canonicalize_model("deepseek/deepseek-v4.1-flash") == \
        "deepseek/deepseek-flash"


def test_live_1017_is_selectable_on_openrouter(fr, monkeypatch):
    monkeypatch.setattr(fr, "_MODEL_RATES_PATH", ROOT / "state/fleet/model_rates.json")
    fr._MODEL_RATES_CACHE = {"mtime": 0.0, "data": None}
    assert fr._model_rate_available("openrouter", "deepseek/deepseek-v4.1-flash-1017") is True
    # The other two lanes still serve the id but are unfunded, so they stay
    # explicitly unavailable. One available lane is enough to un-stage the model.
    assert fr._model_rate_available("deepinfra", "deepseek/deepseek-v4.1-flash-1017") is False
    assert fr._model_rate_available("ppq", "deepseek/deepseek-v4.1-flash-1017") is False
    assert fr.model_is_staged("deepseek/deepseek-v4.1-flash-1017") is False
    assert fr.model_is_staged("deepseek/deepseek-v4.1-flash") is False


def test_staged_guard_is_fail_closed(fr, tmp_path, monkeypatch):
    p = _write_rates(tmp_path, {
        "lane_a": {"m/staged": {"input": 1.0, "output": 1.0, "available": False}},
    })
    monkeypatch.setattr(fr, "_MODEL_RATES_PATH", p)
    fr._MODEL_RATES_CACHE = {"mtime": 0.0, "data": None}
    assert fr.model_is_staged("m/staged") is True
    assert fr._model_rate_available("lane_a", "m/staged") is False
    assert fr.model_is_staged("nope/nope") is False
