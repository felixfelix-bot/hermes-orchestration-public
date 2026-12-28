"""Pure quality/cost model chooser for tier resolution.

The fleet already enforces capability floors. This module answers the next
question: among floor-qualified models, should a measured-better model replace
the list-priority incumbent?

Rules:
  * higher quality + no higher effective cost wins;
  * equal quality + lower effective cost wins;
  * better quality at a higher cost is a trade-off, not an automatic upgrade;
  * unknown quality never invents an advantage.
  * latency can reject a winning model only for an explicitly latency-sensitive
    tier (the manager), and only when enough successful samples exist and a
    qualified alternative is within the budget.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import median
from typing import Iterable, Sequence


@dataclass(frozen=True)
class Choice:
    model: str
    effective_cost: float
    benchmark_score: float | None = None
    latency_ms_per_1k_output: float | None = None
    latency_samples: int = 0


@dataclass(frozen=True)
class Decision:
    choice: Choice | None
    reason: str
    considered: tuple[Choice, ...] = ()


def _better_and_cheaper(challenger: Choice, incumbent: Choice) -> bool:
    """Strict Pareto improvement on quality and effective cost."""
    if challenger.benchmark_score is None or incumbent.benchmark_score is None:
        return False
    if challenger.effective_cost > incumbent.effective_cost:
        return False
    if challenger.benchmark_score < incumbent.benchmark_score:
        return False
    return (challenger.benchmark_score > incumbent.benchmark_score
            or challenger.effective_cost < incumbent.effective_cost)


def _within_latency_budget(choice: Choice, budget_ms: float,
                           min_samples: int) -> bool:
    # Thin/absent telemetry fails open: never exclude on a guess.
    if choice.latency_samples < min_samples:
        return True
    if choice.latency_ms_per_1k_output is None:
        return True
    return choice.latency_ms_per_1k_output <= budget_ms


def select_quality_cost(
    candidates: Iterable[Choice],
    *,
    latency_sensitive: bool = False,
    max_latency_ms_per_1k_output: float | None = None,
    latency_min_samples: int = 5,
) -> Decision:
    """Choose a floor-qualified model by quality dominance then price.

    Candidate order is the operator's declared preference and is used as the
    baseline. Only a model that is better AND no more expensive (or equal and
    cheaper) replaces it. This deliberately avoids an invented quality/price
    exchange rate.

    For a latency-sensitive tier, apply a HARD observed budget after selection:
    if the winner has enough samples and exceeds it, choose the best-quality
    remaining candidate within the budget. When no candidate has enough data,
    behavior is unchanged (fail open).
    """
    ordered: list[Choice] = list(candidates)
    if not ordered:
        return Decision(None, "no_candidates")

    winner = ordered[0]
    for candidate in ordered[1:]:
        if _better_and_cheaper(candidate, winner):
            winner = candidate
    # The reason reflects whether the listed incumbent was displaced.
    reason = ("better_cheaper" if winner is not ordered[0]
              else "listed_priority")

    if (latency_sensitive and max_latency_ms_per_1k_output is not None
            and not _within_latency_budget(
                winner, max_latency_ms_per_1k_output, latency_min_samples)):
        eligible = [c for c in ordered
                    if _within_latency_budget(
                        c, max_latency_ms_per_1k_output, latency_min_samples)]
        if eligible:
            # Highest measured quality among candidates that fit the budget;
            # tie broken by lower effective cost, then declared order.
            known = [c for c in eligible if c.benchmark_score is not None]
            if known:
                winner = min(known, key=lambda c: (
                    -float(c.benchmark_score), c.effective_cost,
                    ordered.index(c)))
                reason = "latency_budget"
            else:
                winner = min(eligible, key=lambda c: (
                    c.effective_cost, ordered.index(c)))
                reason = "latency_budget"
    return Decision(winner, reason, tuple(ordered))


def median_latency_per_1k_output(samples: Sequence[tuple[int, int]]) -> tuple[float | None, int]:
    """Median normalized latency from (duration_ms, completion_tokens) rows.

    Generator speed is normalized per 1,000 COMPLETION tokens so prompt length
    differences do not make long-context models look intrinsically slower.
    Rows with no completion output are excluded by the caller and here.
    """
    rates = []
    for duration_ms, completion_tokens in samples:
        if completion_tokens <= 0 or duration_ms <= 0:
            continue
        rates.append(float(duration_ms) * 1000.0 / float(completion_tokens))
    if not rates:
        return None, 0
    return float(median(rates)), len(rates)
