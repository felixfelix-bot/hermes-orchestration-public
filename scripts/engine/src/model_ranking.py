#!/usr/bin/env python3
"""model_ranking.py — shared deterministic model ranking + bang-for-buck metrics.

This module is the single deterministic ranking layer used by Kev
(``kev_model_policy`` / ``kev_backends``) and the flat router's tier resolver.
It is pure/stdlib-only so both deployment layouts can import it safely.

Canonical inputs:
  * quality levels + hard floors: ``model_benchmarks.yaml`` / ``quality_bands``
  * numeric per-axis scores: optional ``quality_scores`` block on a benchmark
    row (0..1 scale, with provenance/confidence/measured metadata)
  * effective cost: live router ``$/M`` from ``select_provider``
  * same-family snapshot versioning: ``supersedes`` in ``model_benchmarks.yaml``

Derived metrics:
  * ``quality_score`` — task/focus-axis mean of numeric per-axis scores (0..1)
  * ``bang_for_buck`` — per-axis ``score / max(cost, EPS)``
  * ``headroom_per_dollar`` — per-axis
    ``max(0, score - floor_normalized) / (cost - cheapest_cost)`` (None for the
    cheapest candidate / no extra cost)
  * ``composite_efficiency`` — ``quality_score / max(cost, EPS)``

Missing numeric scores are never imputed: candidates without ``quality_scores``
simply have no efficiency metrics and ranking falls back to the discrete
``score`` / candidate order / dominance rules (existing behaviour).
"""
from __future__ import annotations

import math
from typing import Any

AXES = (
    "coding", "tool_use", "reasoning", "math", "data_analysis",
    "vision", "spatial", "chart", "schematic", "writing", "research",
    "context",
)

LEVEL_ORDERS: dict[str, tuple[str, ...]] = {
    "context": ("small", "large", "huge"),
    "coding": ("economy", "solid", "pro"),
    "tool_use": ("ok", "good", "strong"),
    "reasoning": ("basic", "solid", "deep"),
    "math": ("none", "basic", "strong"),
    "data_analysis": ("none", "basic", "strong"),
    "vision": ("none", "basic", "strong"),
    "spatial": ("none", "basic", "strong"),
    "chart": ("none", "basic", "strong"),
    "schematic": ("none", "basic", "strong"),
    "writing": ("none", "basic", "strong"),
    "research": ("none", "basic", "strong"),
}

EPS = 1e-9
DEFAULT_DOMINANCE_COST_TOLERANCE = 0.05
DEFAULT_ECONOMY_UPGRADE_MAX_PREMIUM = 0.02
DEFAULT_STANDARD_UPGRADE_MAX_PREMIUM = 0.25
DEFAULT_STANDARD_QUALITY_GAP = 0.10


def _finite(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def normalized_level(axis: str, value: Any) -> float:
    """Normalize a discrete capability level to 0..1 on its axis order."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        f = _finite(value)
        if f is not None:
            return max(0.0, min(1.0, f))
    order = LEVEL_ORDERS.get(axis) or ()
    if not order or value is None:
        return 0.0
    try:
        idx = order.index(str(value))
    except ValueError:
        return 0.0
    if len(order) == 1:
        return 1.0
    return idx / float(len(order) - 1)


def tier_floor_levels(tier: dict | None) -> dict:
    """Extract discrete floor levels from a tier spec (for headroom metrics)."""
    if not isinstance(tier, dict):
        return {}
    out: dict = {}
    ctx = _finite(tier.get("min_context"))
    if ctx is not None:
        out["context"] = ("huge" if ctx >= 1_000_000
                          else "large" if ctx >= 262_144 else "small")
    mapping = (
        ("min_coding_class", "coding"),
        ("min_tool_use", "tool_use"),
        ("min_reasoning", "reasoning"),
        ("min_math", "math"),
        ("min_data_analysis", "data_analysis"),
        ("min_vision", "vision"),
        ("min_spatial", "spatial"),
        ("min_chart", "chart"),
        ("min_schematic", "schematic"),
    )
    for key, axis in mapping:
        if tier.get(key):
            out[axis] = str(tier[key])
    return out


def _bench_models(bench: dict | None) -> dict:
    if not isinstance(bench, dict):
        return {}
    models = bench.get("models")
    return models if isinstance(models, dict) else bench


def quality_score_record(entry: dict | None) -> tuple[dict[str, float], dict]:
    """Return (axis_scores 0..1, provenance_meta) from a benchmark row."""
    if not isinstance(entry, dict):
        return {}, {}
    q = entry.get("quality_scores")
    if not isinstance(q, dict):
        return {}, {}
    raw = q.get("axes") if isinstance(q.get("axes"), dict) else q
    axes: dict[str, float] = {}
    for axis, value in raw.items():
        if axis not in AXES:
            continue
        f = _finite(value)
        if f is not None:
            axes[axis] = max(0.0, min(1.0, f))
    meta = {k: q.get(k) for k in
            ("version", "scale", "method", "measured", "confidence", "source")
            if k in q}
    return axes, meta


def composite_quality(axes: dict[str, float],
                      focus_axes: list[str] | tuple[str, ...] | None = None
                      ) -> float | None:
    if not axes:
        return None
    if focus_axes:
        vals = [axes[a] for a in focus_axes if a in axes]
        if vals:
            return sum(vals) / len(vals)
    vals = list(axes.values())
    if not vals:
        return None
    return sum(vals) / len(vals)


def _candidate_axes(candidate: dict, bench_entry: dict | None = None
                    ) -> tuple[dict[str, float], dict]:
    axes, meta = quality_score_record(bench_entry or {})
    if not axes:
        if isinstance(candidate.get("quality_axes"), dict):
            axes = {a: max(0.0, min(1.0, float(v)))
                    for a, v in candidate["quality_axes"].items()
                    if a in AXES and _finite(v) is not None}
        else:
            axes, meta = quality_score_record(candidate)
    if not meta and isinstance(candidate.get("quality_meta"), dict):
        meta = dict(candidate["quality_meta"])
    return axes, meta


def candidate_cost(candidate: dict, cost_key: str | None = None) -> float | None:
    keys = [cost_key] if cost_key else []
    keys += ["cost_per_m", "effective_cost", "cost"]
    for key in keys:
        if key and key in candidate:
            f = _finite(candidate.get(key))
            if f is not None:
                return f
    return None


def compute_metrics(candidate: dict, bench_entry: dict | None = None,
                    floor: dict | None = None,
                    baseline_cost: float | None = None,
                    focus_axes: list[str] | tuple[str, ...] | None = None,
                    cost_key: str | None = None) -> dict:
    """Derive numeric quality / bang-for-buck / headroom metrics (pure)."""
    axes, meta = _candidate_axes(candidate, bench_entry)
    cost = candidate_cost(candidate, cost_key)
    quality = composite_quality(axes, focus_axes)
    qpd: dict[str, float] = {}
    hpd: dict[str, float] = {}
    if axes and cost is not None:
        denom = max(cost, EPS)
        for axis, score in axes.items():
            qpd[axis] = score / denom
    if axes and cost is not None and baseline_cost is not None:
        delta = cost - baseline_cost
        if delta > EPS:
            for axis, score in axes.items():
                floor_val = normalized_level(
                    axis, (floor or {}).get(axis)) if floor else 0.0
                headroom = max(0.0, score - floor_val)
                hpd[axis] = headroom / delta
    comp_eff = ((quality / max(cost, EPS))
                if quality is not None and cost is not None else None)
    return {
        "quality_axes": axes,
        "quality_score": quality,
        "quality_meta": meta,
        "bang_for_buck": qpd,
        "headroom_per_dollar": hpd,
        "composite_efficiency": comp_eff,
        "efficiency_available": bool(axes and cost is not None),
    }


def attach_metrics(candidates: list[dict], bench: dict | None = None,
                   floor: dict | None = None,
                   focus_axes: list[str] | tuple[str, ...] | None = None,
                   cost_key: str | None = None) -> list[dict]:
    """Attach deterministic quality/efficiency fields to priced candidates."""
    models = _bench_models(bench)
    finite_costs = [c for c in (candidate_cost(x, cost_key)
                                for x in candidates) if c is not None]
    baseline = min(finite_costs) if finite_costs else None
    for c in candidates:
        entry = models.get(str(c.get("model") or "")) or {}
        c_floor = c.get("band_floor") if isinstance(
            c.get("band_floor"), dict) and c.get("band_floor") else floor
        m = compute_metrics(c, bench_entry=entry, floor=c_floor,
                            baseline_cost=baseline, focus_axes=focus_axes,
                            cost_key=cost_key)
        c.update(m)
    return candidates


def snapshot_supersedes(model: str, bench: dict | None) -> list[str]:
    row = _bench_models(bench).get(model) or {}
    sup = row.get("supersedes")
    if isinstance(sup, str):
        return [sup]
    if isinstance(sup, list):
        return [str(x) for x in sup if x]
    return []


def apply_snapshot_dominance_with_dropped(
        candidates: list[dict], bench: dict | None = None,
        tolerance: float | None = None,
        cost_key: str | None = None) -> tuple[list[dict], dict[str, str]]:
    """Drop superseded snapshots when successor is available near cost.

    Returns ``(kept, dropped_by)`` where ``dropped_by[old] = successor``.
    A successor only dominates if it is present in the candidate list and its
    effective cost is <= predecessor cost * (1 + tolerance).
    """
    if not candidates:
        return candidates, {}
    if tolerance is None:
        tolerance = DEFAULT_DOMINANCE_COST_TOLERANCE
    models = _bench_models(bench)
    by_model = {str(c.get("model") or ""): c for c in candidates
                if c.get("model")}
    dropped: dict[str, str] = {}
    for c in candidates:
        model = str(c.get("model") or "")
        for sub in snapshot_supersedes(model, models):
            if sub == model or sub not in by_model or sub in dropped:
                continue
            c_cost = candidate_cost(c, cost_key)
            s_cost = candidate_cost(by_model[sub], cost_key)
            if c_cost is None or s_cost is None:
                continue
            if c_cost <= s_cost * (1.0 + float(tolerance)) + 1e-12:
                dropped[sub] = model
    kept = [c for c in candidates
            if str(c.get("model") or "") not in dropped]
    return kept, dropped


def apply_snapshot_dominance(candidates: list[dict],
                             bench: dict | None = None,
                             tolerance: float | None = None,
                             cost_key: str | None = None) -> list[dict]:
    kept, _ = apply_snapshot_dominance_with_dropped(
        candidates, bench=bench, tolerance=tolerance, cost_key=cost_key)
    return kept


def superseded_warnings(chosen: str, candidates: list[dict],
                        bench: dict | None = None,
                        tolerance: float | None = None,
                        cost_key: str | None = None) -> list[dict]:
    """Return warnings when ``chosen`` is superseded by an eligible successor."""
    if not chosen:
        return []
    if tolerance is None:
        tolerance = DEFAULT_DOMINANCE_COST_TOLERANCE
    models = _bench_models(bench)
    by_model = {str(c.get("model") or ""): c for c in candidates
                if c.get("model")}
    chosen_c = by_model.get(chosen)
    if chosen_c is None:
        return []
    chosen_cost = candidate_cost(chosen_c, cost_key)
    out: list[dict] = []
    for successor, succ_c in by_model.items():
        if successor == chosen:
            continue
        if chosen not in snapshot_supersedes(successor, models):
            continue
        s_cost = candidate_cost(succ_c, cost_key)
        if chosen_cost is None or s_cost is None:
            continue
        if s_cost <= chosen_cost * (1.0 + float(tolerance)) + 1e-12:
            out.append({"chosen": chosen, "successor": successor,
                        "chosen_cost_per_m": chosen_cost,
                        "successor_cost_per_m": s_cost})
    return out


# ── deterministic choice ────────────────────────────────────────────────────
def _selection_settings(cfg: dict | None) -> dict:
    if isinstance(cfg, dict) and isinstance(cfg.get("selection"), dict):
        return cfg["selection"]
    return {}


def _cost(c: dict) -> float:
    v = _finite(c.get("cost_per_m"))
    if v is None:
        v = _finite(c.get("effective_cost"))
    return v if v is not None else 0.0


def _discrete_score(c: dict) -> float:
    v = _finite(c.get("score"))
    return v if v is not None else 0.0


def _numeric_quality(c: dict) -> float | None:
    v = _finite(c.get("quality_score"))
    if v is not None:
        return v
    axes, _ = quality_score_record(c)
    return composite_quality(axes)


def _all_numeric(candidates: list[dict]) -> bool:
    return bool(candidates) and all(
        _numeric_quality(c) is not None for c in candidates)


def _quality_metric(c: dict, use_numeric: bool) -> float:
    if use_numeric:
        v = _numeric_quality(c)
        if v is not None:
            return v
    return _discrete_score(c)


def _efficiency(c: dict) -> float:
    v = _finite(c.get("composite_efficiency"))
    return v if v is not None else 0.0


def select_candidate(candidates: list[dict], band_info: dict | None = None,
                     cfg: dict | None = None) -> tuple[dict | None, str]:
    """Choose one candidate under the band policy; returns (candidate, reason).

    Order of precedence:
      * visual/operator-ordered tiers keep the tier order;
      * economy: cheapest eligible, with a configurable near-zero-cost upgrade
        (default <=2%) only when quality is strictly higher;
      * standard: cheapest baseline, bounded upgrade only when quality gain is
        material (default normalized gap >=0.10) and cost premium <=25%;
      * premium/unknown: strongest quality under the band ceiling, then lower
        cost, then higher efficiency, then registry order/model id.
    Ties on cost always prefer higher quality (numeric score when all candidates
    have one, else discrete capability score).
    """
    if not candidates:
        return None, "no_candidates"
    band_info = band_info or {}
    dominated = band_info.get("dominated_models")
    if isinstance(dominated, dict) and dominated:
        filtered = [c for c in candidates
                    if str(c.get("model") or "") not in dominated]
        if filtered:
            candidates = filtered
    if band_info.get("tier_order_first"):
        return candidates[0], "tier_order_first"
    sel = _selection_settings(cfg)
    band = str(band_info.get("band") or "")
    use_numeric = _all_numeric(candidates)
    order_index = {id(c): i for i, c in enumerate(candidates)}

    def reg_order(c):
        v = c.get("tier_order")
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        return float(order_index.get(id(c), 999999))

    def q(c):
        return _quality_metric(c, use_numeric)

    def base_key(c):
        return (_cost(c), -q(c), -_efficiency(c), reg_order(c),
                str(c.get("model") or ""))
    by_price = sorted(candidates, key=base_key)
    cheapest = by_price[0]

    if band == "economy":
        max_premium = _finite(sel.get(
            "economy_upgrade_max_premium", DEFAULT_ECONOMY_UPGRADE_MAX_PREMIUM))
        if max_premium is None:
            max_premium = DEFAULT_ECONOMY_UPGRADE_MAX_PREMIUM
        max_premium = max(0.0, max_premium)
        b_cost = _cost(cheapest)
        b_q = q(cheapest)
        budget = (b_cost * (1.0 + max_premium) + 1e-12
                  if b_cost > 0 else b_cost + 1e-12)
        upgraded = [c for c in candidates
                    if c is not cheapest and q(c) > b_q
                    and _cost(c) <= budget]
        if upgraded:
            chosen = sorted(upgraded, key=lambda c: (
                -q(c), -_efficiency(c), _cost(c), reg_order(c),
                str(c.get("model") or "")))[0]
            reason = ("equal_cost_higher_score"
                      if abs(_cost(chosen) - b_cost) <= 1e-12
                      else "economy_near_cost_upgrade")
            return chosen, reason
        first = candidates[0]
        if (first is not cheapest
                and abs(_cost(first) - _cost(cheapest)) <= 1e-12
                and q(first) < q(cheapest)):
            return cheapest, "equal_cost_higher_score"
        return cheapest, "economy_cheapest"

    if band in ("", "premium"):
        chosen = sorted(candidates, key=lambda c: (
            -q(c), _cost(c), -_efficiency(c), reg_order(c),
            str(c.get("model") or "")))[0]
        reason = "premium_quality" if band == "premium" else "quality_first"
        return chosen, reason

    # standard: price-first with a bounded, evidence-visible upgrade path.
    max_premium = _finite(sel.get(
        "standard_upgrade_max_premium", DEFAULT_STANDARD_UPGRADE_MAX_PREMIUM))
    if max_premium is None:
        max_premium = DEFAULT_STANDARD_UPGRADE_MAX_PREMIUM
    min_gap = _finite(sel.get(
        "standard_quality_gap", DEFAULT_STANDARD_QUALITY_GAP))
    if min_gap is None:
        min_gap = DEFAULT_STANDARD_QUALITY_GAP
    c_cost = _cost(cheapest)
    c_q = q(cheapest)
    upgraded: list[dict] = []
    for c in candidates:
        if c is cheapest:
            continue
        qc = q(c)
        if qc <= c_q:
            continue
        denom = max(1.0, abs(qc), abs(c_q))
        gap = (qc - c_q) / denom
        cost_now = _cost(c)
        if c_cost > 0:
            within_budget = cost_now <= c_cost * (1.0 + max_premium) + 1e-12
        else:
            within_budget = cost_now <= c_cost + 1e-12
        if gap >= min_gap and within_budget:
            upgraded.append(c)
    if upgraded:
        chosen = sorted(upgraded, key=lambda c: (
            -q(c), -_efficiency(c), _cost(c), reg_order(c),
            str(c.get("model") or "")))[0]
        return chosen, "bounded_upgrade"
    first = candidates[0]
    if (first is not cheapest
            and abs(_cost(first) - c_cost) <= 1e-12
            and q(cheapest) > q(first)):
        return cheapest, "equal_cost_higher_score"
    return cheapest, "standard_cheapest"


def choose_candidate(candidates: list[dict], band_info: dict | None = None,
                     cfg: dict | None = None) -> dict | None:
    chosen, _ = select_candidate(candidates, band_info, cfg)
    return chosen
