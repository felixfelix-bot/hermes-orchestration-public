"""Tests for the Kev shadow model/dispatch policy."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))
sys.path.insert(0, str(REPO / "scripts" / "engine" / "src"))

import kev_model_policy as kp  # noqa: E402


def _model_resp(model="deepseek/deepseek-flash"):
    return {
        "model": "jaredpalmer/kev-4b-20260924",
        "answers": {
            "best_model": {"type": "choice", "choice": model, "confidence": 0.82},
            "quality_margin": {"type": "score", "score": 1.4},
            "use_openai_quota": {"type": "noul", "noul": 0.2},
        },
        "usage": {"input_tokens": 400, "output_tokens": 0, "cost": 0.0000168},
    }


def test_priority_no_longer_promotes_coding_to_premium_tier():
    # 2026-10-29 burn stop: premium is reserved for visual/schematic/gate work.
    assert kp.choose_tier("coding", 4) == "tier/coding-worker"
    assert kp.choose_tier("coding", 2) == "tier/coding-worker"
    assert kp.choose_tier("plotting", 0) == "tier/visual-consultant"


def test_recommend_model_chooses_eligible_candidate(monkeypatch, tmp_path):
    monkeypatch.setattr(kp, "LOG", tmp_path / "routing.jsonl")
    candidates = [{
        "model": "deepseek/deepseek-flash", "provider": "deepseek",
        "cost_per_m": 0.07, "coding": "pro", "tool_use": "strong",
    }]
    rec = kp.recommend_model(
        {"board": "b", "task_id": "t1", "task_class": "coding", "priority": 2},
        decide_fn=lambda *a, **k: _model_resp(),
        candidates_fn=lambda tier, prio, cls: candidates,
    )
    assert rec["chosen_model"] == "deepseek/deepseek-flash"
    assert rec["tier"] == "tier/coding-worker"
    assert rec["priority"] == kp.tc.operator_priority(None, 2)
    assert (tmp_path / "routing.jsonl").exists()


def test_recommend_model_no_candidates_does_not_call_kev(monkeypatch, tmp_path):
    monkeypatch.setattr(kp, "LOG", tmp_path / "routing.jsonl")
    called = []
    rec = kp.recommend_model(
        {"board": "b", "task_id": "t2", "task_class": "plotting", "priority": 0},
        decide_fn=lambda *a, **k: called.append(1),
        candidates_fn=lambda tier, prio, cls: [],
    )
    assert rec["chosen_model"] is None
    assert called == []


def test_dispatch_decision(monkeypatch, tmp_path):
    monkeypatch.setattr(kp, "LOG", tmp_path / "routing.jsonl")
    resp = {
        "model": "jaredpalmer/kev-4b-20260924",
        "answers": {
            "dispatch_now": {"type": "noul", "noul": 0.9},
            "wait_for_price": {"type": "noul", "noul": 0.1},
            "yield_to_peer": {"type": "noul", "noul": 0.05},
            "expected_slippage_pct": {"type": "score", "score": 1.0},
        },
        "usage": {"input_tokens": 300, "output_tokens": 0, "cost": 0.0000126},
    }
    rec = kp.recommend_dispatch(
        {"board": "b", "task_id": "t3", "task_class": "coding", "priority": 4},
        decide_fn=lambda *a, **k: resp)
    assert rec["kind"] == "dispatch"
    assert rec["answers"]["dispatch_now"]["noul"] == 0.9


def test_latest_rows_dedupes_tasks(tmp_path):
    path = tmp_path / "classifications.db"
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE task_classifications (
        board TEXT, task_id TEXT, content_hash TEXT, task_class TEXT, risk TEXT,
        axes_json TEXT, complexity REAL, projected_context_tokens INTEGER,
        estimated_turns INTEGER, review_required INTEGER, urgency_prior TEXT,
        cost_sensitivity TEXT, confidence REAL, classifier TEXT,
        model_version TEXT, priority INTEGER, batch_eligible INTEGER,
        batch_confidence REAL, requirements_json TEXT, status TEXT, error TEXT,
        classified_at REAL)""")
    con.execute("INSERT INTO task_classifications VALUES "
                "('b','t1','h1','coding','code','{}',0,0,0,0,'','normal',0.8,"
                "'kev','m',3,1,0.9,'{}','ok','',1.0)")
    con.execute("INSERT INTO task_classifications VALUES "
                "('b','t1','h2','coding','code','{}',0,0,0,0,'','normal',0.8,"
                "'kev','m',3,1,0.9,'{}','ok','',2.0)")
    con.commit()
    con.close()
    rows = kp._rows(10, path)
    assert len(rows) == 1
    assert rows[0]["priority"] == 3
    assert rows[0]["axes"] == {}


def test_math_candidate_requires_math_axis(monkeypatch):
    if kp.fr is None or kp.tc is None:
        pytest.skip("flat_router/task_capabilities unavailable")
    monkeypatch.setattr(kp.fr, "_model_passes_benchmarks", lambda **kw: None)
    tiers = {"tier/math": {"min_context": "large",
                           "min_coding_class": "pro",
                           "min_tool_use": "strong"}}
    bench = {"m": {"context_window": 1048576, "coding_class": "pro",
                   "tool_use": "strong", "math": "none"}}
    assert kp._candidate_meets_task(
        "m", bench["m"], "math", "tier/math", tiers, bench) is False
    bench["m"]["math"] = "basic"
    assert kp._candidate_meets_task(
        "m", bench["m"], "math", "tier/math", tiers, bench) is True


def _rec(chosen="deepseek/deepseek-flash", current=None, board="b", task="t1"):
    return {"board": board, "task_id": task, "chosen_model": chosen,
            "current_model": current, "card_content_hash": "h"}


def test_apply_sets_an_unset_override():
    applied, calls = {}, []
    res = kp.apply_recommendation(
        _rec(), applied=applied,
        set_model_fn=lambda b, t, m: calls.append((b, t, m)))
    assert res["action"] == "set"
    assert calls == [("b", "t1", "deepseek/deepseek-flash")]
    assert applied["b/t1"]["model"] == "deepseek/deepseek-flash"


def test_apply_is_noop_when_already_matching():
    applied, calls = {}, []
    res = kp.apply_recommendation(
        _rec(current="deepseek/deepseek-flash"), applied=applied,
        set_model_fn=lambda *a: calls.append(a))
    assert res["action"] == "noop"
    assert calls == []


def test_apply_replaces_a_stale_override():
    """Active overrides are policy-owned now (no manual-pin protection)."""
    applied, calls = {}, []
    res = kp.apply_recommendation(
        _rec(current="gpt-6-astra"), applied=applied,
        set_model_fn=lambda *a: calls.append(a))
    assert res["action"] == "set"
    assert res["reason"] == "replaced_override"
    assert calls == [("b", "t1", "deepseek/deepseek-flash")]


def test_apply_updates_an_override_it_owns():
    applied = {"b/t1": {"model": "deepseek/deepseek-flash"}}
    calls = []
    res = kp.apply_recommendation(
        _rec(chosen="tencent/hy4-preview",
             current="deepseek/deepseek-flash"),
        applied=applied, set_model_fn=lambda b, t, m: calls.append(m))
    assert res["action"] == "set"
    assert calls == ["tencent/hy4-preview"]
    assert applied["b/t1"]["model"] == "tencent/hy4-preview"


def test_apply_skips_when_no_recommendation():
    res = kp.apply_recommendation(
        _rec(chosen=None), applied={}, set_model_fn=lambda *a: None)
    assert res["action"] == "skip"


def test_ready_rows_joins_board_and_cache(tmp_path):
    board_dir = tmp_path / "boards" / "b"
    board_dir.mkdir(parents=True)
    bdb = board_dir / "kanban.db"
    con = sqlite3.connect(bdb)
    con.execute("""CREATE TABLE tasks (
        id TEXT PRIMARY KEY, status TEXT, priority INTEGER, urgency TEXT,
        model_override TEXT, provider_override TEXT, created_at INTEGER,
        title TEXT, body TEXT)""")
    con.execute("INSERT INTO tasks VALUES "
                "('t1','ready',8,'now','gpt-6-astra',NULL,1,'a','b')")
    con.execute("INSERT INTO tasks VALUES "
                "('t2','ready',8,'soon',NULL,NULL,2,'a','b')")
    con.execute("INSERT INTO tasks VALUES "
                "('t3','done',8,'now',NULL,NULL,3,'a','b')")
    con.commit()
    con.close()
    cdb = tmp_path / "classifications.db"
    con = sqlite3.connect(cdb)
    con.execute("""CREATE TABLE task_classifications (
        board TEXT, task_id TEXT, content_hash TEXT, task_class TEXT,
        axes_json TEXT, urgency_prior TEXT, confidence REAL, status TEXT,
        classified_at REAL, priority INTEGER, batch_eligible INTEGER)""")
    for tid, h, cls in (("t1", "h1", "coding"), ("t2", "h2", "code_review")):
        con.execute("INSERT INTO task_classifications VALUES "
                    "('b',?,?,'x','{}','',0.9,'ok',1,2,0)",
                    (tid, h))
    con.commit()
    con.close()
    rows = kp.ready_rows(per_board=2, cache_db=cdb, boards=["b"],
                         board_root=tmp_path / "boards")
    assert {r["task_id"] for r in rows} == {"t1", "t2"}
    by_id = {r["task_id"]: r for r in rows}
    assert by_id["t1"]["model_override"] == "gpt-6-astra"
    assert by_id["t1"]["task_class"] == "x"
    # urgency is re-normalized from the live card (now -> 3, soon -> 2)
    if kp.tc is not None:
        assert by_id["t1"]["priority"] == 3
        assert by_id["t2"]["priority"] == 2


def test_fallback_is_price_first_for_economy():
    cands = [
        {"model": "cheap/one", "cost_per_m": 0.05, "score": 0.4},
        {"model": "strong/two", "cost_per_m": 0.40, "score": 0.9},
    ]
    assert kp._preferred_fallback(cands, {"band": "economy"}) == "cheap/one"


def test_fallback_is_quality_first_for_premium():
    cands = [
        {"model": "cheap/one", "cost_per_m": 0.05, "score": 0.4},
        {"model": "strong/two", "cost_per_m": 0.40, "score": 0.9},
    ]
    assert kp._preferred_fallback(cands, {"band": "premium"}) == "strong/two"
    # Standard is price-first by default: an 8x premium is outside the
    # bounded upgrade budget (25%), so the cheap eligible model wins.
    assert kp._preferred_fallback(cands, {"band": "standard"}) == "cheap/one"


def test_standard_upgrades_to_materially_better_within_budget():
    cands = [
        {"model": "cheap/one", "cost_per_m": 0.100, "score": 0.40},
        {"model": "strong/two", "cost_per_m": 0.120, "score": 0.80},
    ]
    # 20% premium <= 25% budget and clear score gap >= 10%.
    assert kp._preferred_fallback(cands, {"band": "standard"}) == "strong/two"
    assert kp._preferred_fallback(cands, {"band": "economy"}) == "cheap/one"
    assert kp._preferred_fallback(cands, {"band": "premium"}) == "strong/two"


def test_standard_does_not_upgrade_without_material_score_gap():
    cands = [
        {"model": "cheap/one", "cost_per_m": 0.100, "score": 0.80},
        {"model": "slightly/two", "cost_per_m": 0.110, "score": 0.82},
    ]
    assert kp._preferred_fallback(cands, {"band": "standard"}) == "cheap/one"


def test_snapshot_dominance_drops_older_within_tolerance(monkeypatch):
    bench = {
        "deepseek/deepseek-v4.1-flash-1214": {
            "supersedes": ["deepseek/deepseek-v4.1-flash-1017"]},
        "deepseek/deepseek-v4.1-flash-1017": {},
    }
    priced = [
        {"model": "deepseek/deepseek-v4.1-flash-1017", "cost_per_m": 0.100},
        {"model": "deepseek/deepseek-v4.1-flash-1214", "cost_per_m": 0.104},
    ]
    out = kp._apply_snapshot_dominance(priced, bench=bench, tolerance=0.05)
    assert [c["model"] for c in out] == ["deepseek/deepseek-v4.1-flash-1214"]
    # Outside the 5% tolerance both snapshots remain eligible.
    priced[1]["cost_per_m"] = 0.120
    out = kp._apply_snapshot_dominance(priced, bench=bench, tolerance=0.05)
    assert {c["model"] for c in out} == {
        "deepseek/deepseek-v4.1-flash-1017",
        "deepseek/deepseek-v4.1-flash-1214",
    }
    # If 1214 is not deliverable it is absent, so 1017 stays.
    out = kp._apply_snapshot_dominance(priced[:1], bench=bench, tolerance=0.05)
    assert [c["model"] for c in out] == ["deepseek/deepseek-v4.1-flash-1017"]


def test_fallback_respects_visual_tier_order():
    cands = [
        {"model": "astra", "cost_per_m": 0.50, "score": 0.7},
        {"model": "cheaper", "cost_per_m": 0.05, "score": 0.9},
    ]
    assert kp._preferred_fallback(
        cands, {"band": "standard", "tier_order_first": True}) == "astra"


def test_premium_timeout_does_not_downgrade(monkeypatch, tmp_path):
    monkeypatch.setattr(kp, "LOG", tmp_path / "routing.jsonl")
    candidates = [
        {"model": "cheap/one", "provider": "p", "cost_per_m": 0.05,
         "score": 0.4, "band": "premium"},
        {"model": "strong/two", "provider": "p", "cost_per_m": 0.40,
         "score": 0.9, "band": "premium"},
    ]
    rec = kp.recommend_model(
        {"board": "b", "task_id": "t3", "task_class": "code_review",
         "priority": 4, "urgency": "now"},
        decide_fn=lambda *a, **k: None,
        candidates_fn=lambda tier, prio, cls: candidates,
    )
    # candidates_fn leaves band_info empty, so the helper uses the quality
    # ordering (score first), not the price ordering.
    assert rec["chosen_model"] == "strong/two"
    assert rec["fallback_reason"] == "kev_unavailable"


def test_decision_cache_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setattr(kp, "DECISION_CACHE", tmp_path / "cache.jsonl")
    monkeypatch.setattr(kp, "_DECISION_CACHE", None)
    resp = {"answers": {"best_model": {"choice": "m/one"}},
            "model": "ollama_cloud"}
    kp._cache_put("k1", resp, "ollama_cloud")
    hit = kp._cache_get("k1", 24)
    assert hit["answers"]["best_model"]["choice"] == "m/one"
    assert hit["decision_source"] == "ollama_cloud"
    assert kp._cache_get("k1", 0) is None


def test_decision_cache_reloads_external_append(monkeypatch, tmp_path):
    path = tmp_path / "cache.jsonl"
    monkeypatch.setattr(kp, "DECISION_CACHE", path)
    monkeypatch.setattr(kp, "_DECISION_CACHE", None)
    monkeypatch.setattr(kp, "_DECISION_CACHE_MTIME_NS", None)
    assert kp._cache_load() == {}
    path.write_text(json.dumps({
        "key": "from-worker", "created_at": time.time(),
        "answers": {"best_model": {"choice": "m/two"}},
        "backend_model": "kev-latest", "decision_source": "kev_local_async",
    }) + "\n")
    hit = kp._cache_get("from-worker", 24)
    assert hit and hit["decision_source"] == "kev_local_async"
