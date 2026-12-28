#!/usr/bin/env python3
"""quality_bands — task-type quality bands shared by Kev and both dispatchers.

The table lives in ``state/fleet/quality_bands.yaml``. Each task type Kev
classifies has a vetted tier (the candidate universe), mandatory hard axes and
three bands. Economy lowers axis LEVELS; it never removes a mandatory axis.

This module is pure/read-only. It never writes a card or chooses a lane; it
returns the eligible model set for a band and a deterministic cheapest choice.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve()
REPO = HERE.parents[3] if len(HERE.parents) >= 4 else HERE.parents[1]
BOT = Path(os.path.expanduser("~/.hermes/bot"))
STATE = Path(os.path.expanduser("~/.hermes/state/fleet"))

# Ordered levels. Must stay in sync with scripts/engine/src/task_capabilities.py.
LEVELS: dict[str, tuple[str, ...]] = {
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

BANDS = ("economy", "standard", "premium")
_CONFIG_CACHE: dict[str, Any] = {"mtime": 0.0, "data": None}
_BENCH_CACHE: dict[str, Any] = {"mtime": 0.0, "data": None}
_TIER_CACHE: dict[str, Any] = {"mtime": 0.0, "data": None}
_OVERRIDE_CACHE: dict[str, Any] = {"mtime": 0.0, "data": None}


# ── loading ──────────────────────────────────────────────────────────────────
def _paths(name: str) -> list[Path]:
    env = os.environ.get("HERMES_" + name.upper().replace("-", "_"))
    out = []
    if env:
        out.append(Path(env))
    out += [
        BOT / name,
        STATE / name,
        REPO / "state" / "fleet" / name,
    ]
    return out


def _load_yaml(name: str, cache: dict, alt: list[Path] | None = None) -> dict:
    path = None
    for cand in _paths(name) + (alt or []):
        try:
            if cand.exists():
                path = cand
                break
        except Exception:
            continue
    if path is None:
        return {}
    try:
        mtime = path.stat().st_mtime
        if cache.get("data") is not None and mtime == cache.get("mtime"):
            return cache["data"]
        import yaml
        data = yaml.safe_load(path.read_text()) or {}
        if not isinstance(data, dict):
            data = {}
        cache["data"] = data
        cache["mtime"] = mtime
        return data
    except Exception:
        return cache.get("data") or {}


def bands_config() -> dict:
    return _load_yaml("quality_bands.yaml", _CONFIG_CACHE)


def benchmarks() -> dict:
    return _load_yaml("model_benchmarks.yaml", _BENCH_CACHE)


def tiers() -> dict:
    return _load_yaml("model_tiers.yaml", _TIER_CACHE)


def outcome_overrides() -> dict:
    """Outcome-derived per-model/axis levels (auto-applied overlay)."""
    data = _load_yaml("quality_outcome_overrides.yaml", _OVERRIDE_CACHE)
    axes = data.get("axes") if isinstance(data, dict) else None
    return axes if isinstance(axes, dict) else {}


# ── capability mapping ──────────────────────────────────────────────────────
def _context_level(n: Any) -> str:
    try:
        v = int(n or 0)
    except (TypeError, ValueError):
        v = 0
    if v >= 1_000_000:
        return "huge"
    if v >= 262_144:
        return "large"
    return "small"


def _capability(entry: dict, model: str | None = None
                ) -> tuple[dict[str, str], set[str]]:
    """Return (axis -> level, declared axes) for one benchmark row.

    The auto-applied outcome overlay wins over the measured row: it is the
    feedback path from real task outcomes.
    """
    entry = entry or {}
    cap = {
        "context": _context_level(entry.get("context_window")),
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
    declared = set()
    for axis in LEVELS:
        key = (
            "coding_class" if axis == "coding"
            else "context_window" if axis == "context"
            else axis
        )
        if key in entry:
            declared.add(axis)
    if model:
        ov = outcome_overrides().get(model) or {}
        for axis, level in ov.items():
            if axis in LEVELS:
                cap[axis] = str(level)
                declared.add(axis)
    return cap, declared


def _level(axis: str, value: str) -> int:
    order = LEVELS.get(axis) or ()
    try:
        return order.index(str(value))
    except ValueError:
        return 0


def _at_least(axis: str, value: str, minimum: str) -> bool:
    return _level(axis, value) >= _level(axis, minimum)


def _tier_minima(tier: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(tier, dict):
        return out
    if tier.get("min_context"):
        out["context"] = _context_level(tier["min_context"])
    for key, axis in (
        ("min_coding_class", "coding"),
        ("min_tool_use", "tool_use"),
        ("min_reasoning", "reasoning"),
        ("min_math", "math"),
        ("min_data_analysis", "data_analysis"),
        ("min_vision", "vision"),
        ("min_spatial", "spatial"),
        ("min_chart", "chart"),
        ("min_schematic", "schematic"),
    ):
        if tier.get(key):
            out[axis] = str(tier[key])
    return out


def _tier_spec(task_class: str, cfg: dict, tiers_cfg: dict,
               band: str | None = None) -> tuple[str, dict]:
    table = (cfg.get("task_types") or {}).get(task_class) or {}
    tier_name = str(table.get("tier") or "tier/coding-worker")
    band_tiers = table.get("band_tiers")
    if band and isinstance(band_tiers, dict) and band_tiers.get(band):
        tier_name = str(band_tiers[band])
    tier = ((tiers_cfg.get("tiers") or {}).get(tier_name)) or {}
    return tier_name, tier


def _candidate_universe(tier: dict) -> list[str]:
    out: list[str] = []
    for m in list(tier.get("candidates") or []):
        if m not in out:
            out.append(str(m))
    fb = tier.get("fallback_model")
    if fb and fb not in out:
        out.append(str(fb))
    return out


# ── band selection ──────────────────────────────────────────────────────────
def _operator_priority(urgency: Any, priority: Any) -> int:
    try:
        sys.path.insert(0, str(REPO / "scripts" / "engine" / "src"))
        import task_capabilities as tc  # type: ignore
        return int(tc.operator_priority(urgency, priority))
    except Exception:
        u = str(urgency or "").strip().lower()
        if u in ("urgent", "critical", "p0"):
            return 4
        if u == "now":
            return 3
        if u in ("soon", "normal", "high"):
            return 2
        if u in ("defer", "low"):
            return 1
        if u in ("batch", "background"):
            return 0
        try:
            p = int(priority or 0)
        except (TypeError, ValueError):
            p = 0
        return 4 if p >= 80 else 3 if p >= 20 else 2 if p >= 8 else 1 if p >= 1 else 0


def select_band(task_class: str, priority: Any = 2, urgency: Any = None,
                risk: Any = None, review_required: bool = False,
                cfg: dict | None = None) -> str:
    cfg = cfg or bands_config()
    p = _operator_priority(urgency, priority)
    risk = str(risk or "").lower()
    review = bool(review_required)
    if p >= 4:
        return "premium"
    if risk in ("security", "irreversible"):
        return "premium"
    if review and task_class in ("code_review", "schematic_review"):
        return "premium"
    if p >= 3 and task_class in ("code_review", "schematic_review", "math", "data"):
        return "premium"
    if p >= 2:
        return "standard"
    return "economy"


def _is_openai(model: str) -> bool:
    m = str(model or "").lower()
    return m.startswith(("gpt-", "o1", "o3", "o4", "codex"))


def _table(task_class: str, cfg: dict) -> dict:
    return ((cfg.get("task_types") or {}).get(task_class)
            or (cfg.get("task_types") or {}).get("general") or {})


def band_floor(task_class: str, band: str, cfg: dict | None = None) -> dict:
    cfg = cfg or bands_config()
    table = _table(task_class, cfg)
    return dict(((table.get("bands") or {}).get(band) or {}))


def hard_axes(task_class: str, band: str, cfg: dict | None = None) -> list[str]:
    cfg = cfg or bands_config()
    table = _table(task_class, cfg)
    soft = set(table.get("soft") or []) | set(cfg.get("soft_axes") or [])
    axes: list[str] = []
    for axis in list(table.get("mandatory") or []) + list(band_floor(task_class, band, cfg)):
        if axis not in soft and axis in LEVELS and axis not in axes:
            axes.append(axis)
    return axes


def price_ceiling(task_class: str, band: str, cfg: dict | None = None) -> float | None:
    cfg = cfg or bands_config()
    table = _table(task_class, cfg)
    specific = (table.get("price_ceiling_per_m") or {}).get(band)
    default = ((cfg.get("defaults") or {}).get("price_ceiling_per_m") or {}).get(band)
    try:
        v = specific if specific is not None else default
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


# ── eligibility ─────────────────────────────────────────────────────────────
def _score(cap: dict[str, str], axes: list[str]) -> float:
    score = 0.0
    for axis in axes:
        w = 0.5 if axis == "context" else 1.0
        score += w * _level(axis, cap.get(axis, LEVELS[axis][0]))
    return round(score, 3)


def _eligible_for_band(task_class: str, band: str, bench: dict, tiers_cfg: dict,
                       prices: dict | None = None, strict: bool | None = None,
                       relax_unmeasured: bool = False,
                       cfg: dict | None = None) -> list[dict]:
    cfg = cfg or bands_config()
    table = _table(task_class, cfg)
    tier_name, tier = _tier_spec(task_class, cfg, tiers_cfg, band)
    tier_order_first = bool(table.get("tier_order_first", False))
    universe = _candidate_universe(tier)
    minima = _tier_minima(tier)
    floor = band_floor(task_class, band, cfg)
    required = hard_axes(task_class, band, cfg)
    soft = set(table.get("soft") or []) | set(cfg.get("soft_axes") or [])
    if strict is None:
        strict = bool((cfg.get("defaults") or {}).get("strict_measured", False))
    ceiling = price_ceiling(task_class, band, cfg)
    denylist = cfg.get("model_denylist") or {}
    if not isinstance(denylist, dict):
        denylist = {str(m): "denylisted" for m in (denylist or [])}
    models = (bench.get("models") or {}) if isinstance(bench, dict) else {}
    out: list[dict] = []
    for order, model in enumerate(universe):
        if model in denylist:
            continue
        entry = models.get(model)
        if not isinstance(entry, dict) or entry.get("retired"):
            continue
        cap, declared = _capability(entry, model)
        assumed: list[str] = []
        relaxed: list[str] = []
        missing_hard: list[str] = []
        for axis, minimum in floor.items():
            if axis in soft or axis not in LEVELS:
                continue
            if _at_least(axis, cap.get(axis, LEVELS[axis][0]), str(minimum)):
                continue
            # Missing axis (not explicitly "none") may use the tier's vetted
            # minimum. An explicitly measured "none" never gets promoted.
            if (not strict and axis not in declared and axis in minima
                    and _at_least(axis, minima[axis], str(minimum))):
                cap[axis] = minima[axis]
                assumed.append(axis)
                continue
            # Safety valve while an axis is UNMEASURED (no declared value and
            # no tier minimum): do not block every card on a missing benchmark.
            # This is logged as relaxed; measured values and tier minima still
            # gate normally.
            if relax_unmeasured and axis not in declared and axis not in minima:
                relaxed.append(axis)
                continue
            missing_hard.append(axis)
        if missing_hard:
            continue
        price = None
        if isinstance(prices, dict) and model in prices:
            try:
                price = float(prices[model])
            except (TypeError, ValueError):
                price = None
        if price is not None and ceiling is not None and price > ceiling:
            continue
        out.append({
            "model": model,
            "price": price,
            "score": _score(cap, required + list(floor)),
            "assumed_axes": assumed,
            "relaxed_axes": relaxed,
            "hard_axes": required,
            "floor": floor,
            "tier": tier_name,
            "tier_order": order,
            "tier_order_first": tier_order_first,
            "capability": {a: cap.get(a) for a in required + list(floor)},
        })
    return out


# ── public API ──────────────────────────────────────────────────────────────
def eligible_models(task_class: str, band: str, bench: dict | None = None,
                    tiers_cfg: dict | None = None, prices: dict | None = None,
                    strict: bool | None = None, relax_unmeasured: bool = False,
                    cfg: dict | None = None) -> list[dict]:
    return _eligible_for_band(task_class, band,
                              bench if bench is not None else benchmarks(),
                              tiers_cfg if tiers_cfg is not None else tiers(),
                              prices=prices, strict=strict,
                              relax_unmeasured=relax_unmeasured,
                              cfg=cfg or bands_config())


def choose_deterministic(eligible: list[dict],
                         prefer_tier_order: bool = False) -> dict | None:
    """Cheapest eligible; visual tiers keep the operator's tier order first."""
    if not eligible:
        return None
    if prefer_tier_order:
        return sorted(eligible, key=lambda e: (e.get("tier_order", 999),
                                               e.get("price") if e.get("price") is not None else 1e9,
                                               -e["score"], e["model"]))[0]
    priced = [e for e in eligible if e.get("price") is not None]
    if priced:
        return sorted(priced, key=lambda e: (e["price"], -e["score"], e["model"]))[0]
    return sorted(eligible, key=lambda e: (e.get("tier_order", 999),
                                           -e["score"], e["model"]))[0]


def validate_choice(model: str | None, eligible: list[dict],
                    prices: dict | None = None) -> bool:
    if not model:
        return False
    return any(e["model"] == model for e in eligible)


def resolve_candidates(task_class: str, priority: Any = 2, urgency: Any = None,
                       risk: Any = None, review_required: bool = False,
                       bench: dict | None = None, tiers_cfg: dict | None = None,
                       prices: dict | None = None,
                       cfg: dict | None = None) -> dict:
    """Eligible candidates for the selected band, with escalation.

    Returns ``{band, models, details, ceiling, source, assumed_axes}``. The
    caller prices the models and applies the ceiling; this function is pure.
    """
    cfg = cfg or bands_config()
    bench = bench if bench is not None else benchmarks()
    tiers_cfg = tiers_cfg if tiers_cfg is not None else tiers()
    band = select_band(task_class, priority, urgency, risk, review_required, cfg)
    p = _operator_priority(urgency, priority)
    allow_openai = (p >= 3) or task_class in ("plotting", "schematic_review",
                                              "vision_general")
    # Try the selected band, then lower bands. Economy is the vetted floor;
    # a lower band still keeps every mandatory axis (only the levels drop).
    order = (list(reversed(BANDS[:BANDS.index(band) + 1]))
             if band in BANDS else list(BANDS))
    source = "band"
    for candidate_band in order:
        candidate_tier, _ = _tier_spec(task_class, cfg, tiers_cfg, candidate_band)
        details = eligible_models(task_class, candidate_band, bench, tiers_cfg,
                                  prices=prices, cfg=cfg)
        if details and not allow_openai:
            filtered = [d for d in details if not _is_openai(d["model"])]
            if filtered:
                details = filtered
        if details:
            chosen = candidate_band
            if candidate_band != band:
                source = "band_starved"
            return {
                "band": chosen,
                "requested_band": band,
                "tier": candidate_tier,
                "models": [d["model"] for d in details],
                "details": details,
                "ceiling": price_ceiling(task_class, chosen, cfg),
                "source": source,
                "tier_order_first": bool(details[0].get("tier_order_first")),
                "assumed_axes": sorted({a for d in details for a in d["assumed_axes"]}),
                "relaxed_axes": sorted({a for d in details for a in d.get("relaxed_axes", [])}),
            }
    # Last-resort safety valve: an axis with NO measured value and NO tier
    # minimum (today: reasoning on most rows) must not block every card. Retry
    # with those axes relaxed and mark the result loudly.
    for candidate_band in order:
        candidate_tier, _ = _tier_spec(task_class, cfg, tiers_cfg, candidate_band)
        details = eligible_models(task_class, candidate_band, bench, tiers_cfg,
                                  prices=prices, relax_unmeasured=True, cfg=cfg)
        if details and not allow_openai:
            filtered = [d for d in details if not _is_openai(d["model"])]
            if filtered:
                details = filtered
        if details:
            return {
                "band": candidate_band,
                "requested_band": band,
                "tier": candidate_tier,
                "models": [d["model"] for d in details],
                "details": details,
                "ceiling": price_ceiling(task_class, candidate_band, cfg),
                "source": "unmeasured_relaxed",
                "tier_order_first": bool(details[0].get("tier_order_first")),
                "assumed_axes": sorted({a for d in details for a in d["assumed_axes"]}),
                "relaxed_axes": sorted({a for d in details for a in d.get("relaxed_axes", [])}),
            }
    final_tier, _ = _tier_spec(task_class, cfg, tiers_cfg, band)
    return {"band": band, "requested_band": band, "tier": final_tier,
            "models": [], "details": [],
            "ceiling": price_ceiling(task_class, band, cfg),
            "source": "no_eligible_model", "assumed_axes": [],
            "tier_order_first": False, "relaxed_axes": []}


def resolve_model(task_class: str, priority: Any = 2, urgency: Any = None,
                  risk: Any = None, review_required: bool = False,
                  override: str | None = None, bench: dict | None = None,
                  tiers_cfg: dict | None = None, prices: dict | None = None,
                  cfg: dict | None = None) -> dict:
    """Resolve one model: override (if eligible) or cheapest eligible."""
    cand = resolve_candidates(task_class, priority, urgency, risk,
                              review_required, bench, tiers_cfg, prices, cfg)
    details = cand["details"]
    if override:
        for d in details:
            if d["model"] == override:
                return {**cand, "model": override, "source": "override",
                        "reason": "override meets band"}
        # A manual override that violates the band is a safety block: fall
        # through to the deterministic choice and report why.
        chosen = choose_deterministic(details, cand.get("tier_order_first", False))
        return {**cand, "model": chosen["model"] if chosen else None,
                "source": "override_out_of_band",
                "reason": f"override {override!r} not eligible for {cand['band']}"}
    chosen = choose_deterministic(details, cand.get("tier_order_first", False))
    return {**cand, "model": chosen["model"] if chosen else None,
            "source": cand["source"], "reason": "deterministic cheapest eligible"}


# ── CLI (verification / dry-run) ────────────────────────────────────────────
def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="task-type quality bands")
    ap.add_argument("--task", default="general")
    ap.add_argument("--priority", default=2)
    ap.add_argument("--urgency", default=None)
    ap.add_argument("--risk", default=None)
    ap.add_argument("--review-required", action="store_true")
    ap.add_argument("--override", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = resolve_model(args.task, args.priority, args.urgency, args.risk,
                        args.review_required, args.override)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"{args.task} band={res['band']} source={res['source']} "
              f"model={res['model']} eligible={res['models']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
