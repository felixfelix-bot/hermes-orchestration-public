"""Tier-policy guard for the manager lanes (history: deepseek 400 stopgap).

The 2026-10-13 stopgap made `tier/manager-min` / `tier/worker-heavy`
`resolution: listed` with glm-5.3 first, after cheapest-first landed on
deepseek-flash and its thinking-mode 400 killed manager turns.

2026-10-25 supersession: z.ai `ours` ran out of balance, so glm-5.3 is no
longer a candidate. Both tiers stay `resolution: listed`.
2026-12-15: deepseek/deepseek-v4.1-flash-1214 leads, with 1017 retained as the
fallback on lanes without 1214 and deepseek-flash as the outage fallback. The
manager profile still carries the tier ALIAS, never a concrete model pin, so
one exhausted lane cannot take the manager down.
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import yaml

ENGINE = pathlib.Path(__file__).resolve().parent
if str(ENGINE) not in sys.path:
    sys.path.insert(0, str(ENGINE))
_SPEC = importlib.util.spec_from_file_location(
    "stopgap_flat_router", ENGINE / "flat_router.py")
fr = importlib.util.module_from_spec(_SPEC)
sys.modules["stopgap_flat_router"] = fr
_SPEC.loader.exec_module(fr)

ROOT = pathlib.Path(__file__).resolve().parents[2]
MANAGER_TIERS = ("tier/worker-heavy",)
DEEPSEEK = "deepseek/deepseek-flash"


def _load():
    tiers = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())
    bench = yaml.safe_load((ROOT / "state/fleet/model_benchmarks.yaml").read_text())
    return tiers, bench


def test_manager_tiers_use_quality_cost_with_workhorse_incumbent():
    tiers, _ = _load()
    for name in MANAGER_TIERS:
        tier = tiers["tiers"][name]
        assert tier.get("resolution") == "quality_cost", f"{name} not quality_cost"
        assert tier["candidates"][0] == "hermes/workhorse", f"{name} workhorse not first"
        assert "kimi-k3.1-pro" in tier["candidates"], f"{name} lacks measured K3.1"
        assert DEEPSEEK in tier["candidates"], f"{name} dropped deepseek"


def test_manager_profile_does_not_pin_a_concrete_model():
    """The manager profile must carry a tier ALIAS, not a concrete model pin:
    a pin bypasses the registry and one exhausted lane can 503 the manager."""
    delta = yaml.safe_load(
        (ROOT / "config/desired/profiles/manager.delta.yaml").read_text())
    default = str((delta.get("model") or {}).get("default") or "")
    assert default.startswith("tier/"), f"manager default is {default!r}"
    assert default == "tier/fleet-3", f"manager default is {default!r}"


def test_manager_min_is_deprecated_fleet3_alias():
    tiers, _ = _load()
    legacy = tiers["tiers"]["tier/manager-min"]
    floor = tiers["tiers"]["tier/fleet-3"]
    assert legacy.get("deprecated") is True
    assert legacy.get("alias_of") == "tier/fleet-3"
    for key in ("resolution", "min_context", "min_coding_class",
                "min_tool_use", "max_empty_rate", "min_reasoning",
                "fallback_policy", "candidates", "fallback_model"):
        assert legacy[key] == floor[key], key


def test_quality_cost_picks_kimi_when_equal_cost_and_more_capable(tmp_path, monkeypatch):
    tiers, bench = _load()
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_tier_registry", lambda: (tiers, bench))
    monkeypatch.setattr(fr, "_lane_has_key", lambda name: True)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a, **k: (0.0, 0))
    monkeypatch.setattr(fr, "_model_latency_stats", lambda *a, **k: (None, 0))

    def fake_select(model, **kwargs):
        return [fr.ProviderCandidate(name="zai", model=model,
                                     effective_cost=0.5,
                                     dispatch_fn=lambda *a, **k: None,
                                     reason="test")]

    monkeypatch.setattr(fr, "select_provider", fake_select)
    for name in MANAGER_TIERS:
        model, reason, _cost, _considered = fr._tier_resolve_uncached(name)
        assert model == "kimi-k3.1-pro", f"{name} resolved to {model}"
        assert reason == "better_cheaper"
