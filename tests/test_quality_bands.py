"""Task-type quality bands: table completeness, band selection, eligibility."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "engine" / "src"))

import capability_candidates as cc  # noqa: E402
import quality_bands as qb  # noqa: E402
import task_capabilities as tc  # noqa: E402


@pytest.fixture(scope="module")
def cfg():
    return yaml.safe_load((ROOT / "state/fleet/quality_bands.yaml").read_text())


@pytest.fixture(scope="module")
def bench():
    d = yaml.safe_load((ROOT / "state/fleet/model_benchmarks.yaml").read_text())
    return {"models": d.get("models") or {}}


@pytest.fixture(scope="module")
def tiers():
    d = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())
    return {"tiers": d.get("tiers") or {}}


def test_every_task_class_has_a_table(cfg):
    for task_class in tc.TASK_REQUIREMENTS:
        assert task_class in (cfg.get("task_types") or {}), task_class


def test_bands_declare_known_axes(cfg):
    for task_class, table in (cfg.get("task_types") or {}).items():
        mandatory = set(table.get("mandatory") or [])
        soft = set(table.get("soft") or [])
        for band, floor in (table.get("bands") or {}).items():
            assert band in qb.BANDS, (task_class, band)
            for axis in floor:
                assert axis in qb.LEVELS, (task_class, band, axis)
                # Soft axes may be absent from a band; hard ones are checked
                # by test_every_mandatory_axis_is_in_every_band below.
                if axis in mandatory and axis not in soft:
                    assert axis in floor


def test_every_mandatory_axis_is_in_every_band(cfg):
    for task_class, table in (cfg.get("task_types") or {}).items():
        mandatory = set(table.get("mandatory") or [])
        soft = set(table.get("soft") or [])
        for band, floor in (table.get("bands") or {}).items():
            for axis in mandatory - soft:
                assert axis in floor, (task_class, band, axis)


def test_band_selection_priority_and_task_type(cfg):
    assert qb.select_band("coding", 3, "defer", cfg=cfg) == "economy"
    assert qb.select_band("coding", 8, "soon", cfg=cfg) == "standard"
    assert qb.select_band("code_review", 8, "now", cfg=cfg) == "premium"
    assert qb.select_band("docs", 8, "defer", cfg=cfg) == "economy"
    assert qb.select_band("plotting", 8, "now", cfg=cfg) == "standard"


def test_economy_never_drops_a_mandatory_axis(cfg):
    for task_class, table in (cfg.get("task_types") or {}).items():
        soft = set(table.get("soft") or [])
        mandatory = set(table.get("mandatory") or []) - soft
        hard = set(qb.hard_axes(task_class, "economy", cfg))
        assert mandatory <= hard, (task_class, mandatory - hard)


def test_1017_is_excluded_from_visual_tasks(cfg, bench, tiers):
    res = qb.resolve_candidates("plotting", 8, "now", cfg=cfg,
                                bench=bench, tiers_cfg=tiers)
    assert "deepseek/deepseek-v4.1-flash-1017" not in res["models"]
    assert "gpt-6-astra" in res["models"]


def test_visual_tier_order_is_honoured(cfg, bench, tiers):
    res = qb.resolve_candidates("plotting", 8, "now", cfg=cfg,
                                bench=bench, tiers_cfg=tiers)
    assert res["tier_order_first"] is True
    chosen = qb.choose_deterministic(res["details"], True)
    assert chosen["model"] == "gpt-6-astra"


def test_data_premium_keeps_1017(cfg, bench, tiers):
    res = qb.resolve_candidates("data", 8, "now", cfg=cfg,
                                bench=bench, tiers_cfg=tiers)
    assert res["band"] == "premium"
    assert "deepseek/deepseek-v4.1-flash-1017" in res["models"]


def test_known_broken_gpt55_is_denylisted(cfg, bench, tiers):
    for task in ("code_review", "plotting"):
        res = qb.resolve_candidates(task, 8, "now", cfg=cfg,
                                    bench=bench, tiers_cfg=tiers)
        assert "gpt-5.5" not in res["models"], task


def test_manual_override_below_band_fails_closed(cfg, bench, tiers):
    res = qb.resolve_model("plotting", 8, "now",
                           override="deepseek/deepseek-flash",
                           cfg=cfg, bench=bench, tiers_cfg=tiers)
    assert res["model"] != "deepseek/deepseek-flash"
    assert res["source"] == "override_out_of_band"


def test_deterministic_choice_is_cheapest(cfg, bench, tiers):
    res = qb.resolve_candidates("coding", 8, "soon", cfg=cfg,
                                bench=bench, tiers_cfg=tiers)
    details = [dict(d) for d in res["details"]]
    prices = {"deepseek/deepseek-flash": 0.005,
              "deepseek/deepseek-v4.1-flash-1017": 0.136,
              "gpt-5.6-terra": 0.07}
    for d in details:
        if d["model"] in prices:
            d["price"] = prices[d["model"]]
    chosen = qb.choose_deterministic(details)
    assert chosen["model"] == "deepseek/deepseek-flash"


def test_soft_axes_are_in_the_vocabulary():
    assert "writing" in tc.LEVELS
    assert "research" in tc.LEVELS
    cap = cc.capability_from_benchmark({"writing": "basic", "research": "strong"})
    assert cap["writing"] == "basic"
    assert cap["research"] == "strong"


def test_outcome_overlay_wins(monkeypatch):
    monkeypatch.setattr(qb, "outcome_overrides",
                        lambda: {"m/one": {"coding": "pro"}})
    cap, declared = qb._capability({"coding_class": "solid"}, "m/one")
    assert cap["coding"] == "pro"
    assert "coding" in declared
