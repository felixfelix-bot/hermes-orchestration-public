"""Tests for the dispatch-gate reachability guard (2026-09-20).

Regression: `/v1/dispatch_gate` returned `can_dispatch: true, recommended_model:
glm-5.2` while every z.ai provider was exhausted/priced out — quota headroom on
the subscription key does not imply a reachable lane. The gate must never
recommend (or greenlight) a model whose providers are all unreachable.
"""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "dispatch_gate", ROOT / "scripts" / "engine" / "src" / "dispatch_gate.py")
dg = importlib.util.module_from_spec(spec)
sys.modules["dispatch_gate"] = dg
spec.loader.exec_module(dg)

HEADROOM_QUOTA = {
    "ours": {"used_pct": 10.0, "remaining": 10_000_000, "healthy": True},
    "friend": {"used_pct": 10.0, "remaining": 10_000_000, "healthy": True},
}


def _evaluate(**kw):
    base = dict(
        estimated_tokens=1000,
        task_type="coding",
        quota=HEADROOM_QUOTA,
        burn_rate_pct_per_hour={"ours": 0.0, "friend": 0.0},
        converged_rates={"ours": 0.001, "friend": 0.001},
    )
    base.update(kw)
    return dg.evaluate_dispatch(**base)


def test_model_reachable():
    assert dg.model_reachable("glm-5.2", None) is True          # disabled
    assert dg.model_reachable("glm-5.2", frozenset({"ours"})) is True
    assert dg.model_reachable("glm-5.2", frozenset({"deepseek"})) is False
    assert dg.model_reachable("glm-5.2", frozenset()) is False
    assert dg.model_reachable("deepseek/deepseek-flash", frozenset()) is True  # unknown


def test_backcompat_without_reachability_unchanged():
    gate = _evaluate()
    assert gate["can_dispatch"] is True
    assert gate["recommended_model"] == "glm-5.2"


def test_unreachable_preferred_downgrades_to_reachable_fallback():
    gate = _evaluate(reachable_providers=frozenset({"deepseek"}))
    assert gate["can_dispatch"] is True
    assert gate["recommended_model"] == "deepseek/deepseek-flash"
    assert gate["downgraded"] is True
    assert "unreachable" in gate["reason"]


def test_no_reachable_model_holds():
    # No provider can serve anything: the gate must fail closed, not recommend.
    # The fallback must be a DECLARED model (a MODEL_PROVIDERS key) — an
    # undeclared spelling is treated as "unknown => reachable" by model_reachable
    # and would silently greenlight a model that does not route (t_a8866a04).
    gate = _evaluate(reachable_providers=frozenset({"some-unrelated-lane"}),
                     model_fallbacks=("glm-5.3-flash",))
    assert gate["can_dispatch"] is False
    assert gate["recommended_model"] is None
    assert "no reachable model" in gate["reason"]
