#!/usr/bin/env python3
"""Cache-aware flat-router pricing and session cache observation."""
from __future__ import annotations
import sqlite3, sys, types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "scripts" / "engine", ROOT / "scripts" / "engine" / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
import flat_router as fr  # noqa: E402


def test_blend_model_rate_uses_session_ratio():
    row = {"input": 10.0, "cached_input": 1.0, "output": 20.0,
           "cache_hit_ratio": 0.91}
    assert fr._blend_model_rate(row, cache_ratio=0.0) == 10.0 * 0.75 + 20.0 * 0.25
    assert fr._blend_model_rate(row, cache_ratio=1.0) == 1.0 * 0.75 + 20.0 * 0.25


def test_session_cache_info_short_prefix_is_zero_and_large_uses_observed(tmp_path):
    db = tmp_path / "zai_usage.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE api_calls (session_id TEXT, ts REAL, key_name TEXT, prompt_tokens INTEGER, cached_tokens INTEGER)")
    con.execute("INSERT INTO api_calls VALUES (?,?,?,?,?)", ("short", 1000, "lane_a", 5000, 4000))
    con.execute("INSERT INTO api_calls VALUES (?,?,?,?,?)", ("long", 1000, "lane_a", 120000, 90000))
    con.commit(); con.close()
    s = fr._session_cache_info("short", db_path=str(db), now=2000)
    assert s["ratio"] == 0.0 and s["last_lane"] == "lane_a"
    l = fr._session_cache_info("long", db_path=str(db), now=2000)
    assert abs(l["ratio"] - 0.75) < 1e-9 and l["last_lane"] == "lane_a"


def test_kalman_update_learns_observed_cache_ratio(monkeypatch):
    class FakeK:
        def __init__(self): self.vals = []
        def update(self, v): self.vals.append(v)
    p = {"price_kalman": FakeK(), "consumption_kalman": FakeK()}
    monkeypatch.setattr(fr, "_ALL_PROVIDERS", {"lane": p})
    monkeypatch.setattr(fr, "_persist_kalman_state", lambda *a, **k: None)
    fr._update_kalman_after_request("lane", 1.0, 30000, prompt_tokens=25000,
                                    cached_tokens=20000, completion_tokens=5000,
                                    model="m")
    assert abs(p["observed_cache_ratio"] - 0.8) < 1e-9
    assert len(p["price_kalman"].vals) == 1


def test_cache_affinity_penalizes_switching_lane(monkeypatch):
    monkeypatch.setattr(fr, "PROVIDER_MODELS", {"a": {"m"}, "b": {"m"}})
    monkeypatch.setattr(fr, "_passes_live_catalog_guard", lambda *a: True)
    monkeypatch.setattr(fr, "_get_effective_cost", lambda *a, **k: 1.0)
    monkeypatch.setattr(fr, "_apply_exhaust_weight", lambda n, c: c)
    monkeypatch.setattr(fr, "_garbage_mult_or_one", lambda *a: 1.0)
    monkeypatch.setattr(fr, "_make_dispatch_fn", lambda n: (lambda *a, **k: True))
    monkeypatch.setattr(fr, "_model_budget_multiplier", lambda m: 1.0)
    monkeypatch.setattr(fr, "_ollama_quota_diagnostics", lambda n: {})
    monkeypatch.setattr(fr, "_model_rate_row", lambda lane, model: {
        "input": 10.0, "cached_input": 1.0, "output": 20.0})
    monkeypatch.setattr(fr, "_session_cache_info", lambda sid: {
        "ratio": 0.5, "last_lane": "a", "prompt_tokens": 100000, "samples": 3})
    monkeypatch.setattr(fr, "_router_state", types.SimpleNamespace(
        last_good_provider={}, HYSTERESIS_BAND=0.15,
        empty200_penalty=lambda *a: 1.0))
    cands = fr.select_provider("m", caller_class="internal", session_id="s")
    by = {c.name: c.effective_cost for c in cands}
    assert by["a"] == 1.0
    assert abs(by["b"] - (1.0 + 9.0 * 0.5 * 0.75)) < 1e-6


def test_observed_cache_metric_persists_to_model_rates_json(monkeypatch, tmp_path):
    import json
    p = tmp_path / "model_rates.json"
    p.write_text(json.dumps({"version": 1, "lanes": {"lane_x": {"m": {
        "input": 10.0, "cached_input": 1.0, "output": 20.0}}}}))
    monkeypatch.setattr(fr, "_MODEL_RATES_PATH", p)
    monkeypatch.setattr(fr, "_MODEL_RATES_CACHE", {"mtime": 0.0, "data": None})
    monkeypatch.setattr(fr, "_CACHE_METRIC_LAST_WRITE", {})
    prov = {"price_kalman": types.SimpleNamespace(update=lambda v: None),
            "consumption_kalman": types.SimpleNamespace(update=lambda v: None)}
    monkeypatch.setattr(fr, "_ALL_PROVIDERS", {"lane_x": prov})
    monkeypatch.setattr(fr, "_persist_kalman_state", lambda *a, **k: None)
    fr._update_kalman_after_request("lane_x", 1.0, 30000, prompt_tokens=25000,
                                    cached_tokens=20000, completion_tokens=5000,
                                    model="m")
    doc = json.loads(p.read_text())
    assert doc["observed_cache_hit_ratio"]["lane_x"]["m"]["ratio"] == 0.8
    assert doc["observed_cache_hit_ratio"]["lane_x"]["m"]["samples"] == 1
    # Persisted ratio is used when no explicit session ratio is supplied.
    got = fr._model_rate_blended("lane_x", "m")
    want = (0.8 * 1.0 + 0.2 * 10.0) * 0.75 + 20.0 * 0.25
    assert abs(got - want) < 1e-6
