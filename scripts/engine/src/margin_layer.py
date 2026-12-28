"""margin_layer.py — Profit-maximising price optimizer (ADR-005 Layer 2).

Deterministic (NO Kalman) module that computes the profit-maximising price
given a demand estimate (from DemandKalman) and upstream cost (from
PriceKalman / Layer 1).

    profit(price) = demand(price) * (price - upstream_cost)

For linear demand d(p) = a + b*p  (b < 0 typically):

    profit = (a + b*p)(p - c) = a*p - a*c + b*p^2 - b*c*p
    d/dp = a + 2*b*p - b*c = 0
    p* = (b*c - a) / (2*b) = c/2 - a/(2*b)

Equivalently, with demand d(p) = a - b*|p| (b > 0):
    p* = (a + b*c) / (2*b)

The module also considers competitor prices: the announced price is capped
at the cheapest competitor to remain competitive in the marketplace.

This is Layer 2 of the three-layer architecture (ADR-005).  It is the
decision layer between cost tracking (Layer 1) and routing (Layer 3).
"""
from __future__ import annotations

import math

from src.demand_kalman import DemandKalman

__all__ = [
    "compute_profit",
    "optimal_price_linear",
    "compute_optimal_price",
    "margin_floor",
    "announce_price",
    "MarginLayer",
    "MIN_PRICE",
    "MAX_PRICE",
]

# ── Price bounds ────────────────────────────────────────────────────────────

MIN_PRICE: float = 0.001   # floor — never announce a price below this
MAX_PRICE: float = 1e6     # ceiling — sanity bound to avoid runaway values


# ── Pure functions ──────────────────────────────────────────────────────────


def compute_profit(
    price: float,
    intercept: float,
    slope: float,
    cost: float,
) -> float:
    """Compute profit at a given price.

    profit = demand(price) * (price - cost)
           = (intercept + slope * price) * (price - cost)

    Can be negative (selling below cost, or demand is negative at that price).
    """
    demand = intercept + slope * float(price)
    return demand * (float(price) - float(cost))


def optimal_price_linear(
    intercept: float,
    slope: float,
    cost: float,
    min_price: float = MIN_PRICE,
    max_price: float = MAX_PRICE,
) -> float:
    """Analytically solve for the profit-maximising price.

    For demand d(p) = intercept + slope * p:

        profit = d(p) * (p - c)
        d/dp = slope * (p - c) + d(p) = slope*p - slope*c + intercept + slope*p
             = 2*slope*p + intercept - slope*c
        Setting to 0:
        p* = (slope*c - intercept) / (2*slope)
           = (intercept + slope*c) / (2*slope)    [rearranged]
           = c/2 - intercept/(2*slope)             [alternative form]

    For negative slope (the normal case), this gives a maximum.
    For positive slope (unusual), the critical point is a minimum, so the
    optimum lies at the boundary (max_price).

    The result is clamped to [min_price, max_price].

    Args:
        intercept: Demand intercept (demand at zero price).
        slope:     Demand slope (typically negative).
        cost:      Upstream cost per unit.
        min_price: Lower bound on announced price.
        max_price: Upper bound on announced price.

    Returns:
        Optimal price, clamped to [min_price, max_price].
    """
    s = float(slope)
    a = float(intercept)
    c = float(cost)

    # Degenerate case: slope ≈ 0 (perfectly inelastic demand)
    # profit = a * (p - c) → increases without bound if a > 0
    # → return max_price (charge as much as possible)
    if abs(s) < 1e-12:
        if a > 0:
            return max_price
        return min_price

    p_star = (s * c - a) / (2.0 * s)
    # Equivalent: p_star = (a + s * c) / (2 * s) ... let's verify:
    # (s*c - a) / (2*s) = c/2 - a/(2*s)
    # (a + s*c) / (2*s) = a/(2*s) + c/2
    # These are the same: c/2 - a/(2*s) vs a/(2*s) + c/2
    # Wait: (s*c - a)/(2*s) = sc/(2s) - a/(2s) = c/2 - a/(2s)
    #        (a + sc)/(2s) = a/(2s) + sc/(2s) = a/(2s) + c/2
    # So c/2 - a/(2s) ≠ a/(2s) + c/2 unless a/(2s) = 0.
    # The correct derivation:
    # d/dp [(a + s*p)(p - c)] = s*(p-c) + (a + s*p) = s*p - s*c + a + s*p
    #                        = 2*s*p + a - s*c
    # Setting to 0: 2*s*p = s*c - a → p* = (s*c - a) / (2*s)
    # This is correct.

    # For positive slope: the profit function is convex (opens upward),
    # so p_star is a minimum → optimum is at a boundary.
    if s > 0:
        # Convex profit: check both boundaries
        profit_min = compute_profit(min_price, a, s, c)
        profit_max = compute_profit(max_price, a, s, c)
        return max_price if profit_max >= profit_min else min_price

    # For negative slope (normal case): p_star is a maximum.
    # Clamp to bounds.
    return max(min_price, min(p_star, max_price))


def margin_floor(upstream_cost: float, margin_min: float) -> float:
    """Minimum announced price for a gross margin-on-price of ``margin_min``.

    floor = cost / (1 - margin_min)  (so (price-cost)/price >= margin_min).
    margin_min <= 0 (or cost <= 0) => no floor.
    """
    if upstream_cost <= 0 or margin_min <= 0:
        return 0.0
    if margin_min >= 1.0:
        return float("inf")
    return upstream_cost / (1.0 - margin_min)


def compute_optimal_price(
    intercept: float,
    slope: float,
    upstream_cost: float,
    competitor_prices: list[float] | None = None,
    min_price: float = MIN_PRICE,
    max_price: float = MAX_PRICE,
    margin_min: float = 0.0,
    undercut_epsilon: float = 0.0,
) -> float:
    """Compute the optimal announced price.

    Combines the analytical optimum with a **gross-margin floor** (K) and a
    competitor cap, then clamps to [min_price, max_price].

    Policy (Phase K): ``floor = cost/(1-margin_min)`` is a HARD lower bound.
    The competitor cap is ``min(competitor)*(1-undercut_epsilon)`` — we undercut
    the cheapest competitor *whenever the floor allows*. If the floor exceeds
    the cap we **hold at the floor** (never sell below margin); the infeasibility
    is surfaced by :func:`announce_price` as ``cannot_undercut``.
    """
    # Step 1: analytical optimum
    p_opt = optimal_price_linear(
        intercept, slope, upstream_cost, min_price, max_price
    )

    # Step 2: hard margin floor
    floor = margin_floor(upstream_cost, margin_min)
    p = max(p_opt, floor)

    # Step 3: competitor cap (undercut when the floor allows)
    if competitor_prices:
        cap = min(competitor_prices) * (1.0 - undercut_epsilon)
        p = floor if floor > cap else min(p, cap)

    # Step 4: final clamp
    return max(min_price, min(p, max_price))


def announce_price(
    intercept: float,
    slope: float,
    upstream_cost: float,
    competitor_prices: list[float] | None = None,
    min_price: float = MIN_PRICE,
    max_price: float = MAX_PRICE,
    margin_min: float = 0.0,
    undercut_epsilon: float = 0.0,
) -> dict:
    """Like :func:`compute_optimal_price` but returns the decision detail.

    Returns a dict: ``price, floor, cheapest_competitor, cap,
    cannot_undercut, margin`` — so the export path can emit
    ``announced_rate_per_m`` and flag when it cannot both keep margin and
    undercut the market.
    """
    floor = margin_floor(upstream_cost, margin_min)
    cheapest = min(competitor_prices) if competitor_prices else None
    cap = cheapest * (1.0 - undercut_epsilon) if cheapest is not None else None
    price = compute_optimal_price(
        intercept, slope, upstream_cost, competitor_prices,
        min_price, max_price, margin_min, undercut_epsilon,
    )
    margin = (price - upstream_cost) / price if price > 0 else 0.0
    return {
        "price": price,
        "floor": floor,
        "cheapest_competitor": cheapest,
        "cap": cap,
        "cannot_undercut": bool(cap is not None and floor > cap),
        "margin": margin,
    }


# ── MarginLayer (stateful wrapper) ─────────────────────────────────────────


class MarginLayer:
    """Profit-maximising price layer (ADR-005 Layer 2).

    Wraps a DemandKalman instance and provides convenience methods for
    computing optimal prices and profit forecasts.  Contains NO Kalman
    itself — all computation is deterministic given the demand estimate.

    Args:
        demand_kalman:  A DemandKalman instance providing the demand estimate.
        min_price:      Minimum announced price (floor).
        max_price:      Maximum announced price (ceiling).
    """

    def __init__(
        self,
        demand_kalman: DemandKalman,
        min_price: float = MIN_PRICE,
        max_price: float = MAX_PRICE,
        margin_min: float = 0.0,
        undercut_epsilon: float = 0.0,
    ) -> None:
        self._dkf = demand_kalman
        self.min_price = float(min_price)
        self.max_price = float(max_price)
        self.margin_min = float(margin_min)
        self.undercut_epsilon = float(undercut_epsilon)

    @property
    def demand_kalman(self) -> DemandKalman:
        """Underlying DemandKalman instance."""
        return self._dkf

    def optimal_price(
        self,
        upstream_cost: float,
        competitor_prices: list[float] | None = None,
    ) -> float:
        """Compute the profit-maximising announced price.

        Args:
            upstream_cost:      Cost per unit (from Layer 1 / PriceKalman).
            competitor_prices:  Optional list of competitor prices. If provided,
                the announced price is capped at the cheapest competitor.

        Returns:
            Optimal price, clamped to [min_price, max_price] and capped at
            the cheapest competitor.
        """
        return compute_optimal_price(
            intercept=self._dkf.intercept,
            slope=self._dkf.slope,
            upstream_cost=upstream_cost,
            competitor_prices=competitor_prices,
            min_price=self.min_price,
            max_price=self.max_price,
            margin_min=self.margin_min,
            undercut_epsilon=self.undercut_epsilon,
        )

    def announce(self, upstream_cost: float,
                 competitor_prices: list[float] | None = None) -> dict:
        """Full decision detail (floor/cap/cannot_undercut) — see announce_price."""
        return announce_price(
            intercept=self._dkf.intercept,
            slope=self._dkf.slope,
            upstream_cost=upstream_cost,
            competitor_prices=competitor_prices,
            min_price=self.min_price,
            max_price=self.max_price,
            margin_min=self.margin_min,
            undercut_epsilon=self.undercut_epsilon,
        )

    def profit_at_price(self, price: float, upstream_cost: float) -> float:
        """Forecast profit at a given price using the current demand estimate.

        profit = demand(price) * (price - cost)
        """
        return compute_profit(
            price=price,
            intercept=self._dkf.intercept,
            slope=self._dkf.slope,
            cost=upstream_cost,
        )

    def expected_profit(
        self,
        upstream_cost: float,
        competitor_prices: list[float] | None = None,
    ) -> float:
        """Compute expected profit at the optimal price."""
        p_opt = self.optimal_price(upstream_cost, competitor_prices)
        return self.profit_at_price(p_opt, upstream_cost)

    def __repr__(self) -> str:  # pragma: no cover - cosmetic
        return (
            f"MarginLayer(demand={self._dkf!r}, "
            f"min_price={self.min_price}, max_price={self.max_price})"
        )