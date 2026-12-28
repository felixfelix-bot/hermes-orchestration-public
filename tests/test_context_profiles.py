#!/usr/bin/env python3
"""Contract tests for context-guarantee profiles and the economy pool."""
from __future__ import annotations

import copy
import json
import sys
import types
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "scripts" / "engine",
          ROOT / "scripts" / "engine" / "src",
          ROOT / "scripts" / "fleet"):
    sp = str(p)
    if sp in sys.path:
        sys.path.remove(sp)
    sys.path.insert(0, sp)

import context_profiles as cp  # noqa: E402
import quality_bands as qb  # noqa: E402
import router_auto_guard as guard  # noqa: E402


def _flat_router():
    # Import lazily: flat_router adds the live bot/src directory to sys.path.
    # Restore repo paths after import so tests stay order-independent.
    for p in (ROOT / "scripts" / "engine",
              ROOT / "scripts" / "engine" / "src",
              ROOT / "scripts" / "fleet"):
        sp = str(p)
        if sp in sys.path:
            sys.path.remove(sp)
        sys.path.insert(0, sp)
    import flat_router as fr
    for p in (ROOT / "scripts" / "engine",
              ROOT / "scripts" / "engine" / "src",
              ROOT / "scripts" / "fleet"):
        sp = str(p)
        if sp in sys.path:
            sys.path.remove(sp)
        sys.path.insert(0, sp)
    return fr


def _load():
    cfg = cp.load_config(ROOT / "state" / "fleet" / "model_context.yaml")
    tiers = yaml.safe_load((ROOT / "state" / "fleet" / "model_tiers.yaml").read_text())
    bench = yaml.safe_load((ROOT / "state" / "fleet" / "model_benchmarks.yaml").read_text())
    qcfg = yaml.safe_load((ROOT / "state" / "fleet" / "quality_bands.yaml").read_text())
    reg = json.loads((ROOT / "config" / "desired" / "router" /
                      "model_context_registry.json").read_text())
    return cfg, tiers, bench, qcfg, reg


def test_context_metadata_valid_and_aliases_match_computed_windows():
    cfg, tiers, _bench, _qcfg, reg = _load()
    fr = _flat_router()
    assert fr.__file__.startswith(str(ROOT))
    errors = cp.validation_errors(cfg, tiers, fr.PROVIDER_MODELS, reg)
    assert errors == []
    assert cp.computed_window("tier/auto", cfg, tiers) == 262144
    assert cp.computed_window("tier/auto-1m", cfg, tiers) == 1048576
    assert reg["tier/auto"] == 262144
    assert reg["tier/auto-1m"] == 1048576
    # concrete catalog limits fixed from the same canonical metadata
    assert cp.effective_context("glm-5.3-flash", cfg) == 1048576
    assert reg["glm-5.3-flash"] == 1048576
    assert reg["qwen4-35b-a3b"] == 1048576
    assert reg["nemotron-3-super"] == 262144


def test_profiles_filter_models_and_guard_request_size():
    cfg, _tiers, _bench, _qcfg, _reg = _load()
    cands = [{"model": m} for m in (
        "nemotron-3-super", "gpt-5.5", "glm-5.3-flash",
        "deepseek/deepseek-v4.1-flash-1214", "qwen4-35b-a3b")]
    auto = [c["model"] for c in cp.filter_candidates(cands, "tier/auto", cfg)]
    assert "nemotron-3-super" in auto
    assert "gpt-5.5" in auto
    long = [c["model"] for c in cp.filter_candidates(cands, "tier/auto-1m", cfg)]
    assert "nemotron-3-super" not in long and "gpt-5.5" not in long
    assert set(long) == {"glm-5.3-flash", "deepseek/deepseek-v4.1-flash-1214",
                         "qwen4-35b-a3b"}
    # A 300K-token request cannot enter a 262K-effective model even in auto.
    guarded = [c["model"] for c in cp.filter_candidates(
        cands, "tier/auto", cfg, request_tokens=300000, reserve_tokens=8192)]
    assert "gpt-5.5" not in guarded and "nemotron-3-super" not in guarded
    assert "deepseek/deepseek-v4.1-flash-1214" in guarded


def test_validation_rejects_stale_registry_and_missing_lane_metadata():
    cfg, tiers, _bench, _qcfg, reg = _load()
    bad_cfg = copy.deepcopy(cfg)
    bad_cfg["models"]["deepseek/deepseek-v4.1-flash-1214"]["lanes"].pop("deepseek")
    fr = _flat_router()
    errs = cp.validation_errors(bad_cfg, tiers, fr.PROVIDER_MODELS, reg)
    assert any("deepseek/deepseek-v4.1-flash-1214" in e and "missing lane" in e
               for e in errs)

    bad_reg = dict(reg)
    bad_reg["tier/auto"] = 1310720
    errs2 = cp.validation_errors(cfg, tiers, fr.PROVIDER_MODELS, bad_reg)
    assert any("tier/auto" in e and "registry window" in e for e in errs2)


def test_economy_pool_selected_only_for_economy_band_and_preserves_high_tiers():
    _cfg, tiers, bench, qcfg, _reg = _load()
    assert "tier/economy-worker" in tiers["tiers"]
    candidates = set(tiers["tiers"]["tier/economy-worker"]["candidates"])
    assert candidates == {"glm-5.3-flash"}
    assert "nemotron-3-super" not in candidates
    assert "qwen4-35b-a3b" not in candidates
    docs_eco = qb.resolve_candidates("docs", priority=0, urgency="low",
                                     bench=bench, tiers_cfg=tiers, cfg=qcfg)
    assert docs_eco["band"] == "economy"
    assert docs_eco["tier"] == "tier/economy-worker"
    assert "glm-5.3-flash" in docs_eco["models"]
    assert "nemotron-3-super" not in docs_eco["models"]
    assert "qwen4-35b-a3b" not in docs_eco["models"]
    # standard docs stays on the established coding-worker pool
    docs_std = qb.resolve_candidates("docs", priority=2, urgency="normal",
                                     bench=bench, tiers_cfg=tiers, cfg=qcfg)
    assert docs_std["band"] == "standard"
    assert docs_std["tier"] == "tier/coding-worker"
    assert "deepseek/deepseek-v4.1-flash-1214" in docs_std["models"]


def test_router_auto_guard_detects_hash_and_marker_drift(tmp_path):
    repo = tmp_path / "repo"
    bot = tmp_path / "bot"
    for rel, live_rel in guard.FILES.items():
        a, b = repo / rel, bot / live_rel
        a.parent.mkdir(parents=True, exist_ok=True)
        b.parent.mkdir(parents=True, exist_ok=True)
        text = "# marker\n"
        if rel == "scripts/engine/zai_proxy.py":
            text += "_AUTO_TIER_PROFILES = {}\ntier/auto-1m\n_auto_triage_request\n"
        elif rel == "scripts/engine/src/auto_triage.py":
            text += "context_profile\ncontext_profiles\n"
        elif rel == "scripts/engine/src/context_profiles.py":
            text += "tier/auto-1m\ndef effective_context():\n"
        elif rel == "scripts/engine/src/model_ranking.py":
            text += "select_candidate\nbang_for_buck\napply_snapshot_dominance\n"
        a.write_text(text)
        b.write_text(text)
    assert guard.check_files(repo, bot) == []
    (bot / "zai_proxy.py").write_text("# stale\n")
    errs = guard.check_files(repo, bot)
    assert any("hash drift" in e for e in errs)
    assert any("lacks marker" in e for e in errs)


def test_router_auto_guard_posts_operator_alert_on_failure(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    bot = tmp_path / "bot"
    for rel, live_rel in guard.FILES.items():
        a, b = repo / rel, bot / live_rel
        a.parent.mkdir(parents=True, exist_ok=True)
        b.parent.mkdir(parents=True, exist_ok=True)
        text = "# marker\n"
        if rel == "scripts/engine/zai_proxy.py":
            text += "_AUTO_TIER_PROFILES = {}\ntier/auto-1m\n_auto_triage_request\n"
        elif rel == "scripts/engine/src/auto_triage.py":
            text += "context_profile\ncontext_profiles\n"
        elif rel == "scripts/engine/src/context_profiles.py":
            text += "tier/auto-1m\ndef effective_context():\n"
        elif rel == "scripts/engine/src/model_ranking.py":
            text += "select_candidate\nbang_for_buck\napply_snapshot_dominance\n"
        a.write_text(text)
        b.write_text(text)
    (bot / "zai_proxy.py").write_text("# stale\n")
    calls = {}
    fake = types.SimpleNamespace(
        post_alert=lambda msg, **kw: calls.update({"msg": msg, **kw}) or "posted")
    monkeypatch.setitem(sys.modules, "operator_alert", fake)
    rc = guard.main(["--repo-dir", str(repo), "--bot-dir", str(bot),
                     "--alert", "--alert-topic", "fleet-auto-guard"])
    assert rc == 1
    assert calls["topic"] == "fleet-auto-guard"
    assert "Fleet auto guard failed" in calls["msg"]
    assert "hash drift" in calls["msg"]
