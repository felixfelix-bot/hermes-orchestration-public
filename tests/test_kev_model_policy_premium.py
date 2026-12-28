"""Burn-stop policy tests: premium models are visual/schematic only."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))
sys.path.insert(0, str(REPO / "scripts" / "engine" / "src"))

import kev_model_policy as kp  # noqa: E402


def test_priority_does_not_promote_coding():
    assert kp.choose_tier("coding", 4) == "tier/coding-worker"
    assert kp.choose_tier("code_review", 4) == "tier/consultant"
    assert kp.choose_tier("schematic_review", 4) == "tier/schematic-review"
    assert kp.choose_tier("plotting", 0) == "tier/visual-consultant"


def test_openai_only_for_visual_classes():
    assert kp._openai_allowed({}, 4, "coding") is False
    assert kp._openai_allowed({}, 4, "code_review") is False
    assert kp._openai_allowed({}, 4, "schematic_review") is True
    assert kp._openai_allowed({}, 4, "plotting") is True
    assert kp._openai_allowed({"min_vision": "basic"}, 0, "coding") is True


def test_low_confidence_label_falls_back_to_deterministic(monkeypatch, tmp_path):
    monkeypatch.setattr(kp, "LOG", tmp_path / "routing.jsonl")
    monkeypatch.setattr(
        kp.tc, "classify_task",
        lambda title, body: {"task_class": "coding", "risk": "code",
                             "review_required": True, "confidence": 0.8,
                             "classifier": "deterministic"})
    candidates = [{"model": "deepseek/deepseek-flash", "provider": "deepseek",
                   "cost_per_m": 0.005, "score": 1}]
    row = {
        "board": "b", "task_id": "t_low_conf",
        "task_class": "schematic_review", "classifier": "kev_low_conf",
        "confidence": 0.55, "priority": 3,
        "title": "Spawn path: protocol_violation loses the verdict",
        "body": "gateway flap kills fresh workers",
    }
    rec = kp.recommend_model(
        row,
        config={"kev_model": "x", "kev_timeout_ms": 1000, "no_cache": True},
        decide_fn=lambda *a, **k: {"answers": {
            "best_model": {"type": "choice", "choice": "deepseek/deepseek-flash"}}},
        candidates_fn=lambda tier, prio, cls: candidates,
    )
    assert rec["task_class"] == "coding"
    assert rec["tier"] == "tier/coding-worker"
    assert rec["chosen_model"] == "deepseek/deepseek-flash"


def _fake_band(monkeypatch, tier: dict, models: list[str]):
    monkeypatch.setattr(kp, "QUALITY_BANDS_ENABLED", True)
    monkeypatch.setattr(kp, "_tiers", lambda: {"tier/x": tier})
    monkeypatch.setattr(kp, "_bench", lambda: {})
    monkeypatch.setattr(kp, "_history", lambda: {})

    class FakeQB:
        @staticmethod
        def resolve_candidates(*a, **k):
            return {"band": "standard", "source": "test", "ceiling": None,
                    "details": [{"model": m, "score": 10 - i}
                                for i, m in enumerate(models)]}

    monkeypatch.setattr(kp, "qb", FakeQB)
    monkeypatch.setattr(kp, "_candidate_price",
                        lambda model, entry, tier, priority, task_class, spatial:
                        {"model": model, "provider": "deepseek",
                         "cost_per_m": 0.005})

def test_coding_band_strips_premium_models(monkeypatch):
    _fake_band(monkeypatch, {}, ["gpt-5.6-terra", "deepseek/deepseek-flash"])
    cands, _ = kp.build_band_candidates("tier/x", 3, "coding")
    names = [c["model"] for c in cands]
    assert "gpt-5.6-terra" not in names
    assert "deepseek/deepseek-flash" in names


def test_schematic_band_keeps_premium_models(monkeypatch):
    _fake_band(monkeypatch, {"min_schematic": "basic"},
               ["gpt-6-astra", "deepseek/deepseek-flash"])
    cands, _ = kp.build_band_candidates("tier/x", 3, "schematic_review")
    names = [c["model"] for c in cands]
    assert "gpt-6-astra" in names


def test_retry_strips_premium_even_for_schematic(monkeypatch):
    _fake_band(monkeypatch, {"min_schematic": "basic"},
               ["gpt-6-astra", "deepseek/deepseek-flash"])
    cands, _ = kp.build_band_candidates("tier/x", 3, "schematic_review", retry=True)
    names = [c["model"] for c in cands]
    assert "gpt-6-astra" not in names
    assert "deepseek/deepseek-flash" in names


def test_kev_candidates_drop_1017_when_1214_is_deliverable_and_near_cost(monkeypatch):
    """Integrated 1214-vs-1017 dominance in build_band_candidates."""
    m1214 = "deepseek/deepseek-v4.1-flash-1214"
    m1017 = "deepseek/deepseek-v4.1-flash-1017"
    monkeypatch.setattr(kp, "QUALITY_BANDS_ENABLED", True)
    monkeypatch.setattr(kp, "_tiers", lambda: {"tier/x": {}})
    monkeypatch.setattr(kp, "_bench", lambda: {
        m1214: {"supersedes": [m1017]}, m1017: {}})
    monkeypatch.setattr(kp, "_history", lambda: {})

    costs = {m1017: 0.100, m1214: 0.104}

    class FakeQB:
        @staticmethod
        def resolve_candidates(*a, **k):
            return {"band": "standard", "source": "test", "ceiling": None,
                    "details": [
                        {"model": m1214, "score": 20},
                        {"model": m1017, "score": 20},
                    ]}

    monkeypatch.setattr(kp, "qb", FakeQB)
    monkeypatch.setattr(kp, "_candidate_price",
                        lambda model, entry, tier, priority, task_class, spatial:
                        {"model": model, "provider": "ollama_cloud",
                         "cost_per_m": costs[model]})
    cands, _ = kp.build_band_candidates("tier/x", 3, "coding")
    assert [c["model"] for c in cands] == [m1214]

    # 1214 beyond the dominance tolerance: both remain, price-first picks 1017.
    costs[m1214] = 0.200
    cands, _ = kp.build_band_candidates("tier/x", 3, "coding")
    assert {c["model"] for c in cands} == {m1214, m1017}
    assert kp._preferred_fallback(cands, {"band": "economy"}) == m1017

    # 1214 not deliverable (absent from priced set): 1017 remains available.
    monkeypatch.setattr(kp, "_candidate_price",
                        lambda model, entry, tier, priority, task_class, spatial:
                        ({"model": model, "provider": "ollama_cloud",
                          "cost_per_m": 0.100} if model == m1017 else None))
    cands, _ = kp.build_band_candidates("tier/x", 3, "coding")
    assert [c["model"] for c in cands] == [m1017]
