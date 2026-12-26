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
MANAGER_TIERS = ("tier/manager-min", "tier/worker-heavy")
DEEPSEEK = "deepseek/deepseek-flash"


def _load():
    tiers = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())
    bench = yaml.safe_load((ROOT / "state/fleet/model_benchmarks.yaml").read_text())
    return tiers, bench


PRIMARY = "deepseek/deepseek-v4.1-flash-1214"
FALLBACK_SNAPSHOT = "deepseek/deepseek-v4.1-flash-1017"


def test_manager_tiers_are_listed_with_1214_first_and_1017_next():
    tiers, _ = _load()
    for name in MANAGER_TIERS:
        tier = tiers["tiers"][name]
        assert tier.get("resolution") == "listed", f"{name} not listed"
        cands = tier["candidates"]
        assert cands[0] == PRIMARY, (
            f"{name} first candidate is {cands[0]!r}, expected {PRIMARY}")
        assert cands[1] == FALLBACK_SNAPSHOT, (
            f"{name} second candidate is {cands[1]!r}, expected 1017 fallback")
        assert "hermes/workhorse" not in cands, (
            f"{name} still lists generic hermes/workhorse")
        assert tier["fallback_model"] == DEEPSEEK, (
            f"{name} fallback is {tier['fallback_model']!r}")
        assert "glm-5.3" not in cands, (
            f"{name} re-added glm-5.3 while z.ai is out of balance")


def test_manager_profile_does_not_pin_a_concrete_model():
    """The manager profile must carry a tier ALIAS, not a concrete model pin:
    a pin bypasses the registry and one exhausted lane can 503 the manager."""
    delta = yaml.safe_load(
        (ROOT / "config/desired/profiles/manager.delta.yaml").read_text())
    default = str((delta.get("model") or {}).get("default") or "")
    assert default.startswith("tier/"), f"manager default is {default!r}"
    assert default == "tier/manager-min", f"manager default is {default!r}"


def test_listed_resolution_picks_1214_then_falls_back_to_1017(tmp_path, monkeypatch):
    tiers, bench = _load()
    monkeypatch.setattr(fr, "_BOT_DIR", str(tmp_path))
    monkeypatch.setattr(fr, "_tier_killswitch_active", lambda: False)
    monkeypatch.setattr(fr, "_tier_registry", lambda: (tiers, bench))
    monkeypatch.setattr(fr, "_lane_has_key", lambda name: True)
    monkeypatch.setattr(fr, "_model_empty_rate", lambda *a, **k: (0.0, 0))

    def fake_select(model, **kwargs):
        return [fr.ProviderCandidate(name="zai", model=model,
                                     effective_cost=0.5,
                                     dispatch_fn=lambda *a, **k: None,
                                     reason="test")]

    monkeypatch.setattr(fr, "select_provider", fake_select)
    for name in MANAGER_TIERS:
        model, reason, _cost, _considered = fr._tier_resolve_uncached(name)
        assert model == PRIMARY, f"{name} resolved to {model}"
        assert reason == "listed_priority"

    # When 1214 has no deliverable lane, the next listed candidate (1017) wins.
    def fake_select_1017_only(model, **kwargs):
        if model == PRIMARY:
            return [fr.ProviderCandidate(name="fallback", model=model,
                                         effective_cost=float("inf"),
                                         dispatch_fn=lambda *a, **k: None,
                                         reason="no 1214 lane")]
        return [fr.ProviderCandidate(name="zai", model=model,
                                     effective_cost=0.5,
                                     dispatch_fn=lambda *a, **k: None,
                                     reason="test")]

    monkeypatch.setattr(fr, "select_provider", fake_select_1017_only)
    for name in MANAGER_TIERS:
        model, reason, _cost, _considered = fr._tier_resolve_uncached(name)
        assert model == FALLBACK_SNAPSHOT, f"{name} resolved to {model}"
        assert reason == "listed_priority"
