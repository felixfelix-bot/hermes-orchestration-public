"""Phase 3 routing config: Kimi K3.1 visual/spatial fallback + OpenAI market."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
ENGINE = ROOT / "scripts" / "engine"
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))
_SPEC = importlib.util.spec_from_file_location("phase3_flat_router",
                                               ENGINE / "flat_router.py")
fr = importlib.util.module_from_spec(_SPEC)
sys.modules["phase3_flat_router"] = fr
_SPEC.loader.exec_module(fr)

VISUAL_TIERS = (
    "tier/review-spatial",
    "tier/vision-plot",
    "tier/schematic-review",
    "tier/spatial-worker",
    "tier/visual-consultant",
)


def _tiers():
    return yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())


def _bench():
    return yaml.safe_load((ROOT / "state/fleet/model_benchmarks.yaml").read_text())


def test_kimi_has_visual_and_spatial_benchmark():
    bench = _bench()["models"]["kimi-k3.1"]
    assert bench["vision"] == "basic"
    assert bench["spatial"] == "basic"
    assert bench["context_window"] >= 262144


def test_visual_tiers_use_kimi_after_openai():
    tiers = _tiers()["tiers"]
    bench = _bench()["models"]
    for name in VISUAL_TIERS:
        tier = tiers[name]
        assert tier["resolution"] == "listed", name
        assert tier["candidates"][0] == "gpt-6-astra", name
        assert "kimi-k3.1" in tier["candidates"], name
        assert "glm-4.6v" not in tier["candidates"], name
        for cand in tier["candidates"]:
            assert cand in bench, f"{name}: {cand} has no benchmark entry"


def test_manager_premium_is_openai_first():
    tier = _tiers()["tiers"]["tier/manager-premium"]
    assert tier["resolution"] == "listed"
    # gpt-5.5 returns HTTP 400 on the node-f Codex account; terra is the
    # working OpenAI model and still satisfies "OpenAI first".
    assert tier["candidates"][0] == "gpt-5.6-terra"
    assert "gpt-5.5" in tier["candidates"]
    assert tier["fallback_model"] == "deepseek/deepseek-flash"


def test_openrouter_allowlist_and_no_batch_in_sync():
    models = fr.PROVIDER_MODELS["openrouter"]
    assert "kimi-k3.1" in models
    assert "glm-5.3" in models
    assert "glm-5.3-flash" in models
    assert "deepseek/deepseek-v4-pro" not in models
    every = [m for lane in fr.PROVIDER_MODELS.values() for m in lane]
    assert not any(":batch" in m for m in every)


def test_zai_proxy_openrouter_mapping():
    src = (ENGINE / "zai_proxy.py").read_text()
    assert '"kimi-k3.1":' in src
    assert '"moonshotai/kimi-k3.1-pro"' in src
    assert '"glm-5.3-flash":' in src


def test_deepseek_fallback_is_funded():
    data = json.loads((ROOT / "state/fleet/model_fallbacks.json").read_text())
    assert data["deepseek/deepseek-flash"] == ["tencent/hy4-preview"]


def test_openrouter_rates_and_batch_registry():
    data = json.loads((ROOT / "state/fleet/or_model_rates.json").read_text())
    for model in ("moonshotai/kimi-k3.1-pro", "z-ai/glm-5.3",
                  "z-ai/glm-5.3-flash"):
        assert model in data["models"], model
    batch = data["batch_models"]
    assert "z-ai/glm-5.3-flash:batch" in batch
    assert "deepseek/deepseek-v4.1-flash:batch" in batch
    # GLM 5.3 batch is intentionally not used: it costs more than sync.
    assert batch["z-ai/glm-5.3:batch"]["input"] > data["models"]["z-ai/glm-5.3"]["input"]


def test_live_catalog_guard_accepts_provider_short_id(monkeypatch):
    monkeypatch.setattr(
        fr, "_load_live_catalog",
        lambda: {"openrouter": {"catalog_complete": True,
                                "models": ["kimi-k3.1-pro"]}})
    monkeypatch.setattr(
        fr, "_resolve_model_for_provider",
        lambda provider, model: "moonshotai/kimi-k3.1-pro")
    assert fr._passes_live_catalog_guard("openrouter", "kimi-k3.1") is True


def test_live_catalog_guard_rejects_unlisted_version(monkeypatch):
    monkeypatch.setattr(
        fr, "_load_live_catalog",
        lambda: {"openrouter": {"catalog_complete": True,
                                "models": ["deepseek-v4.1-flash-1017"]}})
    monkeypatch.setattr(
        fr, "_resolve_model_for_provider",
        lambda provider, model: "deepseek/deepseek-v4.1-flash")
    assert fr._passes_live_catalog_guard(
        "openrouter", "deepseek/deepseek-flash") is False
