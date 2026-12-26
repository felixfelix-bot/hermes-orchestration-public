#!/usr/bin/env python3
"""capability_candidates.py — benchmark-derived candidates for a task class.

Pure helper used by the dispatch gate to replace the hardcoded per-task model
pins. It maps ``model_benchmarks.yaml`` entries onto the capability axes in
``task_capabilities`` and returns models that meet the task's floor.

It performs no I/O: the caller supplies the parsed benchmark registry.
"""
from __future__ import annotations

from typing import Any

import task_capabilities as tc

_CODE_CLASSES = {"coding", "code_review", "schematic_review", "plotting",
                 "math", "data"}
_CODING_RANK = {"economy": 0, "solid": 1, "pro": 2}
_TOOL_RANK = {"ok": 0, "good": 1, "strong": 2}
_CONTEXT_RANK = {"small": 0, "large": 1, "huge": 2}


def context_level(context_window: int | None) -> str:
    try:
        n = int(context_window or 0)
    except (TypeError, ValueError):
        n = 0
    if n >= 1_000_000:
        return "huge"
    if n >= 262_144:
        return "large"
    return "small"


def capability_from_benchmark(entry: dict) -> dict[str, str]:
    """Map one model_benchmarks.yaml entry to capability axes."""
    entry = entry or {}
    return {
        "context": context_level(entry.get("context_window")),
        "coding": str(entry.get("coding_class") or "economy"),
        "tool_use": str(entry.get("tool_use") or "ok"),
        "reasoning": str(entry.get("reasoning") or "basic"),
        "math": str(entry.get("math") or "none"),
        "data_analysis": str(entry.get("data_analysis") or "none"),
        "vision": str(entry.get("vision") or "none"),
        "spatial": str(entry.get("spatial") or "none"),
        "chart": str(entry.get("chart") or "none"),
        "schematic": str(entry.get("schematic") or "none"),
        "writing": str(entry.get("writing") or "none"),
        "research": str(entry.get("research") or "none"),
    }


def _passes_floor(cap: dict, floor: dict | None) -> bool:
    """True when the capability map meets every axis in a quality floor."""
    if not isinstance(floor, dict) or not floor:
        return True
    for axis, minimum in floor.items():
        if axis not in tc.LEVELS:
            continue
        if not tc.level_at_least(axis, cap.get(axis, tc.LEVELS[axis][0]),
                                 str(minimum)):
            return False
    return True


def _quality(entry: dict, cap: dict, axes: list[str] | None = None) -> tuple:
    """Rank by the task's own axes first, then the general workhorse axes."""
    out = []
    for axis in (axes or []):
        order = tc.LEVELS.get(axis)
        if not order:
            continue
        try:
            out.append(order.index(str(cap.get(axis, order[0]))))
        except ValueError:
            out.append(0)
    out += [
        _CONTEXT_RANK.get(cap["context"], 0),
        _CODING_RANK.get(cap["coding"], 0),
        _TOOL_RANK.get(cap["tool_use"], 0),
    ]
    return tuple(out)


def models_from_benchmarks(
    bench: dict[str, Any] | None,
    task_class: str,
    *,
    projected_context_tokens: int = 0,
    priority: str = "normal",
    quality_floor: dict | None = None,
    limit: int = 16,
) -> list[str]:
    """Return capability-qualified model ids, best first.

    - ``retired`` entries are skipped.
    - ``projected_context_tokens`` filters by the model's context window.
    - high/urgent priority prefers pro/deep models when any qualify; it never
      empties the pool (falls back to the normal set).
    - the result is deterministic and price-agnostic; the router picks the
      cheapest deliverable lane among them.
    """
    models = (bench or {}).get("models") or {}
    if not isinstance(models, dict):
        return []
    req = tc.requirement_for(task_class)
    all_rows: list[tuple[tuple, str, dict]] = []
    floor_rows: list[tuple[tuple, str, dict]] = []
    try:
        want_ctx = int(projected_context_tokens or 0)
    except (TypeError, ValueError):
        want_ctx = 0
    for model, entry in models.items():
        if not isinstance(entry, dict) or entry.get("retired"):
            continue
        if want_ctx and int(entry.get("context_window") or 0) < want_ctx:
            continue
        cap = capability_from_benchmark(entry)
        if not req.satisfied_by(cap):
            continue
        row = (_quality(entry, cap, list(req.axes)), str(model), entry)
        all_rows.append(row)
        if _passes_floor(cap, quality_floor):
            floor_rows.append(row)
    # Safety: a floor that excludes every model must not empty the pool.
    rows = floor_rows or all_rows
    if not rows:
        return []

    _p = str(priority or "normal").lower()
    try:
        _p_num = int(_p)
    except (TypeError, ValueError):
        _p_num = -1
    high = _p in ("urgent", "now", "high") or _p_num >= 8
    if high and task_class in _CODE_CLASSES:
        preferred = [r for r in rows
                     if r[0][1] >= _CODING_RANK["pro"] or r[0][0] >= _CONTEXT_RANK["huge"]]
        if preferred:
            rows = preferred

    rows.sort(key=lambda r: (-r[0][0], -r[0][1], r[1]))
    return [r[1] for r in rows[:max(1, int(limit))]]


# Curated fallback when the benchmark registry lacks an axis (today: review,
# plotting, schematic). The tier registry is the fleet's vetted candidate set.
TASK_TIER = {
    "coding": "tier/coding-worker",
    "code_review": "tier/worker-heavy",
    "research": "tier/consultant",
    "docs": "tier/coding-worker",
    "mechanical": "tier/coding-worker",
    "plotting": "tier/vision-plot",
    "schematic_review": "tier/schematic-review",
    "vision_general": "tier/spatial-worker",
}


def models_from_tiers(tiers: dict[str, Any] | None, task_class: str) -> list[str]:
    """Return the curated tier candidate list for a task class."""
    tier_name = TASK_TIER.get(task_class)
    if not tier_name:
        return []
    tier = ((tiers or {}).get("tiers") or {}).get(tier_name) or {}
    out: list[str] = []
    for m in list(tier.get("candidates") or []):
        if m not in out:
            out.append(str(m))
    fb = tier.get("fallback_model")
    if fb and fb not in out:
        out.append(str(fb))
    return out


def models_for_task(
    bench: dict[str, Any] | None,
    tiers: dict[str, Any] | None,
    task_class: str,
    *,
    projected_context_tokens: int = 0,
    priority: str = "normal",
    quality_floor: dict | None = None,
    limit: int = 24,
) -> list[str]:
    """Benchmark-qualified candidates, then curated tiers as a fallback."""
    out = models_from_benchmarks(
        bench, task_class, projected_context_tokens=projected_context_tokens,
        priority=priority, quality_floor=quality_floor, limit=limit)
    # The tier fallback is the fleet's vetted pool, but it must not smuggle a
    # model past the task floor or the quality floor. Filter it; only if that
    # empties the pool do we fall back to the unfiltered tier (never 503).
    req = tc.requirement_for(task_class)
    models_cfg = (bench or {}).get("models") or {}
    filtered, unfiltered = [], []
    for m in models_from_tiers(tiers, task_class):
        unfiltered.append(m)
        entry = models_cfg.get(m)
        if not isinstance(entry, dict):
            # A tier is the fleet's vetted pool: a model with no benchmark row
            # is still a legitimate fallback (it simply has no measured axes).
            filtered.append(m)
            continue
        cap = capability_from_benchmark(entry)
        if not req.satisfied_by(cap):
            continue
        if not _passes_floor(cap, quality_floor):
            continue
        filtered.append(m)
    for m in (filtered or unfiltered):
        if m not in out:
            out.append(m)
    return out[:max(1, int(limit))]
