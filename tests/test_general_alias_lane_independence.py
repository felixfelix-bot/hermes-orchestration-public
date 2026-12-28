#!/usr/bin/env python3
"""General workhorse alias must not be a one-lane SPOF (2026-11-03).

The fleet's 2026-10-09 workhorse-SPOF plan proposed widening
``hermes/workhorse`` from a two-lane alias to every lane that carries the
underlying DeepSeek V4.1 Flash model. It was never implemented; the OpenAI
lane was then removed (operator directive 2026-10-12), leaving the alias on
DeepSeek Direct alone. When that account hit zero the whole manager tier
failed even though OpenRouter was funded.

These tests pin the invariant, not one incident:

* every lane that genuinely serves the same DeepSeek V4.1 Flash model declares
  ``hermes/workhorse``;
* every declaring lane has a dispatch translation (a registry entry without a
  translation is the documented "every dispatch 400s" trap);
* the alias's cost-lookup row covers every declaring lane;
* no known substitution trap carries the alias (PPQ's older V4, Chutes' older
  V4, Ollama Cloud 2's per-model paywall, the removed ollama_cloud_3, OpenAI's
  review/spatial-reserved lane, OpenCode Go's legacy V4);
* the tier fallback is multi-lane, not the primary's single lane;
* a 402 on one external provider advances to the next provider.

Parsed with ``ast`` (no import) where possible: importing ``zai_proxy`` has
heavy side effects and ``flat_router``'s path bootstrap can pick up a deployed
copy. The runtime candidate check and the 402 test import explicitly.
"""
from __future__ import annotations

import ast
import contextlib
import io
import sys
import urllib.error
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "scripts" / "engine"
FLAT = ENGINE / "flat_router.py"
ZAI = ENGINE / "zai_proxy.py"
TIERS = ROOT / "state" / "fleet" / "model_tiers.yaml"

ALIAS = "hermes/workhorse"

# Every lane whose committed catalog genuinely serves the same DeepSeek V4.1
# Flash weights. Add a lane here only after a live canary proves the model
# identity (see the 2026-10-09 plan's substitution warnings).
EXPECTED_ALIAS_LANES = {
    "deepseek",
    "openrouter",
    "neuralwatt",
    "deepinfra",
    "ollama_cloud",
    "ollama_cloud_4",
    "routstr",
    "routstrd",
}

# Lanes that must NOT carry the alias. Each has a documented model-identity or
# entitlement reason.
FORBIDDEN_ALIAS_LANES = {
    "openai_codex",   # reserved for spatial/review (operator directive 2026-10-12)
    "chutes",         # older V4 (0731/TEE), not V4.1 Flash
    "ppq",            # no V4.1 Flash slug; older V4 only
    "ollama_cloud_2", # premium ids 402 per-model ("not included in free usage")
    "ollama_cloud_3", # lane removed 2026-10-04 (unfunded 403)
    "opencode_go",    # legacy V4 flash slug only
    "telnyx",         # Kimi-only by operator decision
}


def _module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def _assign_value(path: Path, name: str):
    """literal_eval the first assignment of *name* (Assign or AnnAssign)."""
    for node in _module(path).body:
        if isinstance(node, ast.AnnAssign) \
                and isinstance(node.target, ast.Name) \
                and node.target.id == name:
            return ast.literal_eval(node.value)
        if isinstance(node, ast.Assign) \
                and any(isinstance(t, ast.Name) and t.id == name
                        for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} assignment not found in {path}")


def _providers() -> dict[str, set[str]]:
    return _assign_value(FLAT, "PROVIDER_MODELS")


def _translations() -> dict[str, dict[str, str]]:
    return _assign_value(ZAI, "_PROVIDER_MODEL_NAMES")


def _cost_map() -> dict[str, dict[str, str]]:
    return _assign_value(ZAI, "_MODEL_ID_TO_PROVIDER_ID")


def test_alias_is_declared_on_every_genuine_lane():
    providers = _providers()
    declared = {lane for lane, models in providers.items() if ALIAS in models}
    assert declared == EXPECTED_ALIAS_LANES, (
        "hermes/workhorse lane set drifted; expected "
        f"{sorted(EXPECTED_ALIAS_LANES)}, got {sorted(declared)}. "
        "Add/remove only on a verified model-identity change."
    )


def test_every_alias_lane_has_a_dispatch_translation():
    providers = _providers()
    translations = _translations()
    declared = {lane for lane, models in providers.items() if ALIAS in models}
    missing = sorted(lane for lane in declared
                     if ALIAS not in translations.get(lane, {}))
    assert not missing, (
        "these lanes declare hermes/workhorse but have no "
        f"_PROVIDER_MODEL_NAMES translation: {missing} — dispatch would 400")


def test_alias_cost_map_covers_every_declaring_lane():
    providers = _providers()
    cost_map = _cost_map()
    declared = {lane for lane, models in providers.items() if ALIAS in models}
    covered = set(cost_map.get(ALIAS, {}))
    missing = sorted(declared - covered)
    assert not missing, (
        "the alias's cost-lookup row misses these lanes; they would price as "
        f"unknown/+inf: {missing}")


def test_substitution_traps_do_not_carry_the_alias():
    providers = _providers()
    for lane in sorted(FORBIDDEN_ALIAS_LANES):
        assert ALIAS not in providers.get(lane, set()), (
            f"{lane} must not carry {ALIAS}: it does not serve the same "
            "DeepSeek V4.1 Flash weights (silent-substitution risk)")
    assert "ollama_cloud_3" not in providers, (
        "ollama_cloud_3 was removed from every registry on 2026-10-04")


def test_alias_resolves_to_multiple_candidates_at_runtime():
    if str(ENGINE) not in sys.path:
        sys.path.insert(0, str(ENGINE))
    import flat_router  # noqa: PLC0415 — explicit, after sys.path setup

    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        cands = flat_router.select_provider(ALIAS, task_type="coding")
    names = {c.name for c in cands if c.name != "fallback"}
    assert len(names) >= 2, (
        "the alias resolved to fewer than two provider lanes at runtime: "
        f"{sorted(names)}")
    # The declared set is the ceiling; a live-catalog/health gate may omit a
    # lane transiently, but it must never invent one.
    assert names <= EXPECTED_ALIAS_LANES, (
        f"runtime candidates include unregistered lanes: "
        f"{sorted(names - EXPECTED_ALIAS_LANES)}")


def test_tier_fallbacks_are_multilane():
    tiers = yaml.safe_load(TIERS.read_text())["tiers"]
    providers = _providers()
    for name in ("tier/worker-heavy",
                 "tier/coding-worker", "tier/delegation"):
        spec = tiers[name]
        fb = spec["fallback_model"]
        lanes = [lane for lane, models in providers.items() if fb in models]
        assert fb != "deepseek/deepseek-flash", (
            f"{name}.fallback_model is still the primary's single-lane model")
        assert len(lanes) >= 2, (
            f"{name}.fallback_model={fb!r} resolves to {lanes}; a fallback "
            "must itself be multi-lane")


def test_alias_benchmark_matches_the_canonical_identity():
    """The alias is the same model on every lane, so its capability row must
    match the canonical. The old ``262144`` / ``solid`` / ``good`` placeholder
    made ``tier/manager-min`` skip the alias entirely."""
    bench = yaml.safe_load((ROOT / "state" / "fleet" / "model_benchmarks.yaml")
                           .read_text())["models"]
    alias = bench[ALIAS]
    canonical = bench["deepseek/deepseek-flash"]
    for key in ("context_window", "coding_class", "tool_use"):
        assert alias[key] == canonical[key], (
            f"{ALIAS}.{key}={alias[key]!r} != canonical "
            f"{canonical[key]!r}; the alias serves the same weights")


def test_alias_passes_the_minima_of_the_tiers_it_leads():
    """A tier whose first candidate is the alias must actually select it.

    Measured 2026-11-03: the stale benchmark row failed manager-min's
    ``pro``/``strong`` minima, so the tier resolved to ``kimi-k3`` (262k) and
    Hermes auto-lowered its compression threshold from 500k to ~262k.
    """
    rank_class = {"economy": 0, "solid": 1, "pro": 2}
    rank_tool = {"ok": 0, "good": 1, "strong": 2}
    bench = yaml.safe_load((ROOT / "state" / "fleet" / "model_benchmarks.yaml")
                           .read_text())["models"]
    tiers = yaml.safe_load(TIERS.read_text())["tiers"]
    alias = bench[ALIAS]
    for name in ("tier/worker-heavy",):
        spec = tiers[name]
        assert spec["candidates"][0] == ALIAS, (name, spec["candidates"][:2])
        assert alias["context_window"] >= spec["min_context"], name
        assert rank_class[alias["coding_class"]] >= rank_class[spec["min_coding_class"]], name
        assert rank_tool[alias["tool_use"]] >= rank_tool[spec["min_tool_use"]], name


def test_402_advances_to_the_next_provider(monkeypatch):
    """A 402 on the first external provider must not be terminal."""
    src = ENGINE / "src"
    for p in (str(ENGINE), str(src)):
        if p not in sys.path:
            sys.path.insert(0, p)
    import external_failover  # noqa: PLC0415 — explicit path setup

    providers = {
        "a": {"base_url": "http://a.invalid", "key": "ka"},
        "b": {"base_url": "http://b.invalid", "key": "kb"},
    }
    unfunded: list[str] = []
    funded: list[str] = []

    monkeypatch.setattr(external_failover, "is_provider_funded", lambda _n: True)
    monkeypatch.setattr(external_failover, "mark_unfunded",
                        lambda n: unfunded.append(n))
    monkeypatch.setattr(external_failover, "mark_funded",
                        lambda n: funded.append(n))
    monkeypatch.setattr(external_failover, "is_content_empty",
                        lambda _b: (False, False))

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"choices":[{"message":{"content":"ok"}}]}'

    def _urlopen(req, timeout=None):
        if req.full_url.startswith("http://a.invalid"):
            raise urllib.error.HTTPError(
                req.full_url, 402, "Payment Required", None, None)
        return _Resp()

    monkeypatch.setattr(external_failover.urllib.request, "urlopen", _urlopen)

    ok, body, provider = external_failover.try_external_failover(
        b'{"messages":[]}', providers,
        model_cost_fn=lambda name, _model: 1.0 if name == "a" else 2.0)

    assert ok is True and body and provider == "b", (ok, body, provider)
    assert unfunded == ["a"], unfunded
    assert funded == ["b"], funded


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
