#!/usr/bin/env python3
"""Tests for the price-based dispatch gate (2026-09-28).

The fleet froze with `ours locked (weekly 100%)` while the flat market had
healthy, cheap non-z.ai lanes (deepseek via ollama_cloud). Root cause: the
dispatch gate vetoed on a *quota window* before ever consulting the market
(src/dispatch_gate.py Dimension 2), so a drained z.ai key held the whole board.

These tests pin the corrected contract: **the router's price is the only
decision variable.**

  * z.ai at 100% + a cheap reachable market lane  -> DISPATCH (the RED case)
  * every lane priced to +inf                     -> REQUEUE, no global lock
  * cheapest price above the task's ceiling       -> WAIT for a cheaper window
  * urgent                                        -> uncapped (pay to unblock)
  * market is None (rollback / legacy caller)     -> old quota behaviour

The module under test is loaded from THIS repo copy by path (not
`~/.hermes/bot`), so the test pins the change being reviewed, in-repo and
hermetically.
"""
from __future__ import annotations

import importlib.util
import math
import pathlib

import pytest

# ── Load the repo-local src/dispatch_gate.py by path ────────────────────────
_DG_PATH = pathlib.Path(__file__).resolve().parent / "src" / "dispatch_gate.py"
_spec = importlib.util.spec_from_file_location("dispatch_gate_under_test", _DG_PATH)
dg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dg)
evaluate_dispatch = dg.evaluate_dispatch
resolve_price_ceiling = dg.resolve_price_ceiling
DEFAULT_DISPATCH_BUDGET = dg.DEFAULT_DISPATCH_BUDGET


# ── fixtures ────────────────────────────────────────────────────────────────

def _exhausted_quota() -> dict:
    """Both z.ai keys pinned at 100% — the exact freeze shape."""
    return {
        "ours":   {"used_pct": 100.0, "remaining": 0.0, "healthy": True},
        "friend": {"used_pct": 100.0, "remaining": 0.0, "healthy": True},
    }


def _cheap_market(model: str = "deepseek/deepseek-flash",
                  provider: str = "ollama_cloud",
                  price: float = 0.02) -> dict:
    return {
        "all_inf": False,
        "best_model": model,
        "best_provider": provider,
        "best_lane": provider,
        "effective_price_per_m": price,
        "by_model": {model: {"provider": provider, "price": price}},
        "reachable_providers": [provider],
    }


def _call(**over) -> dict:
    base = dict(
        estimated_tokens=20_000,
        task_type="coding",
        quota=_exhausted_quota(),
        burn_rate_pct_per_hour={"ours": 0.0, "friend": 0.0},
        converged_rates={"ours": 0.001, "friend": 0.001},
    )
    base.update(over)
    return evaluate_dispatch(**base)


# ── the RED case: z.ai exhausted, market has a cheap lane ───────────────────

class TestMarketPriceBeatsQuotaVeto:
    def test_zai_exhausted_but_cheap_market_lane_dispatches(self):
        """The whole point: a drained z.ai key must not hold the board when the
        market quotes an affordable lane."""
        out = _call(market=_cheap_market())
        assert out["can_dispatch"] is True, out["reason"]
        assert out["recommended_model"] == "deepseek/deepseek-flash"
        assert out["chosen_provider"] == "ollama_cloud"
        assert out["effective_price_per_m"] == pytest.approx(0.02, abs=1e-9)
        assert "ollama_cloud" in out["reason"] or "0.02" in out["reason"]

    def test_expiring_free_quota_priced_below_paygo_is_chosen(self):
        """'Don't leave quota on the table': idle quota is priced low by the
        router's time-decay and must beat PAYGO."""
        out = _call(market=_cheap_market(model="glm-5.2", provider="ours",
                                         price=0.001))
        assert out["can_dispatch"] is True
        assert out["chosen_provider"] == "ours"
        assert out["effective_price_per_m"] < 0.01


class TestAllLanesPricedOut:
    def test_all_inf_requeues_without_global_lock(self):
        market = {
            "all_inf": True,
            "best_model": None,
            "best_provider": None,
            "best_lane": None,
            "effective_price_per_m": float("inf"),
            "by_model": {},
            "reachable_providers": [],
        }
        out = _call(market=market)
        assert out["can_dispatch"] is False
        assert out["all_inf"] is True
        assert "priced out" in out["reason"].lower()
        assert out["recommended_model"] is None


class TestPriceCeiling:
    def test_price_above_ceiling_waits(self):
        out = _call(market=_cheap_market(price=3.0),
                    price_ceiling_per_m=0.5)
        assert out["can_dispatch"] is False
        assert "ceiling" in out["reason"].lower()

    def test_price_at_or_below_ceiling_dispatches(self):
        out = _call(market=_cheap_market(price=0.1),
                    price_ceiling_per_m=0.5)
        assert out["can_dispatch"] is True

    def test_urgent_is_uncapped(self):
        """Urgent may pay a premium to unblock — no ceiling."""
        out = _call(market=_cheap_market(price=3.0), urgency="now")
        assert out["can_dispatch"] is True
        assert out["price_ceiling_per_m"] is None

    def test_normal_ceiling_comes_from_budget(self):
        out = _call(market=_cheap_market(price=3.0), urgency="soon")
        assert out["can_dispatch"] is False
        assert out["price_ceiling_per_m"] == DEFAULT_DISPATCH_BUDGET["soon"]


class TestResolvePriceCeiling:
    def test_urgency_vocabulary(self):
        assert resolve_price_ceiling("now", DEFAULT_DISPATCH_BUDGET) is None
        assert resolve_price_ceiling("urgent", DEFAULT_DISPATCH_BUDGET) is None
        assert resolve_price_ceiling("soon", DEFAULT_DISPATCH_BUDGET) == \
            DEFAULT_DISPATCH_BUDGET["soon"]
        assert resolve_price_ceiling("defer", DEFAULT_DISPATCH_BUDGET) == \
            DEFAULT_DISPATCH_BUDGET["defer"]
        assert resolve_price_ceiling("batch", DEFAULT_DISPATCH_BUDGET) == \
            DEFAULT_DISPATCH_BUDGET["batch"]

    def test_operator_budget_override(self):
        assert resolve_price_ceiling("soon", {"soon": 9.99}) == 9.99


class TestHardwareStillGatesFirst:
    def test_board_required_but_absent_holds_even_with_cheap_market(self):
        out = _call(market=_cheap_market(), hardware_req="board",
                    hardware_state={"board_present": False,
                                    "lock_status": "free"})
        assert out["can_dispatch"] is False
        assert "hardware" in out["reason"].lower()


class TestMarketQuoteView:
    """quote_for_models() must summarise select_provider() without dialing."""

    def _load_repo_flat_router(self):
        import os
        import sys
        import types
        bot = os.path.expanduser("~/.hermes/bot")
        if os.path.isdir(bot) and bot not in sys.path:
            sys.path.insert(0, bot)  # router_state lives here on a host
        engine = str(pathlib.Path(__file__).resolve().parent)
        if engine not in sys.path:
            sys.path.insert(0, engine)
        spec = importlib.util.spec_from_file_location(
            "flat_router_under_test", pathlib.Path(engine) / "flat_router.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["flat_router_under_test"] = mod
        spec.loader.exec_module(mod)
        return mod

    def test_quote_picks_cheapest_reachable_across_models(self):
        try:
            fr = self._load_repo_flat_router()
        except Exception as e:  # pragma: no cover - host-only dependency
            pytest.skip(f"flat_router import unavailable: {e}")

        def fake_select_provider(model, task_type="coding",
                                 estimated_tokens=10000, difficulty="medium",
                                 caller_class="internal"):
            from types import SimpleNamespace
            if "deepseek" in model:
                return [SimpleNamespace(name="ollama_cloud", model="m",
                                        effective_cost=0.02)]
            return [SimpleNamespace(name="fallback", model=model,
                                    effective_cost=float("inf"))]

        fr.select_provider = fake_select_provider
        q = fr.quote_for_models(["glm-5.2", "deepseek/deepseek-flash"])
        assert q["all_inf"] is False
        assert q["best_model"] == "deepseek/deepseek-flash"
        assert q["best_provider"] == "ollama_cloud"
        assert q["effective_price_per_m"] == pytest.approx(0.02)
        assert q["by_model"]["glm-5.2"]["price"] == math.inf

    def test_quote_all_inf_when_no_model_has_a_lane(self):
        try:
            fr = self._load_repo_flat_router()
        except Exception as e:  # pragma: no cover
            pytest.skip(f"flat_router import unavailable: {e}")
        from types import SimpleNamespace
        fr.select_provider = lambda model, **k: [
            SimpleNamespace(name="fallback", model=model,
                            effective_cost=float("inf"))]
        q = fr.quote_for_models(["glm-5.2"])
        assert q["all_inf"] is True
        assert q["effective_price_per_m"] == math.inf
        assert q["best_provider"] is None


class TestLegacyRollbackPath:
    def test_market_none_uses_quota_headroom(self):
        """Rollback: without a market quote the old quota behaviour is intact."""
        out = _call(quota={
            "ours":   {"used_pct": 10.0, "remaining": 10_000_000, "healthy": True},
            "friend": {"used_pct": 10.0, "remaining": 10_000_000, "healthy": True},
        })
        assert out["can_dispatch"] is True

    def test_market_none_and_exhausted_holds(self):
        out = _call()
        assert out["can_dispatch"] is False
