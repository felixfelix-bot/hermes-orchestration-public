#!/usr/bin/env python3
"""kev_recalibrate — auto-apply outcome-derived quality level changes.

Reads `kev_history.json` and writes `quality_outcome_overrides.yaml`, which the
quality-band resolver applies on top of the measured benchmark levels.

Guardrails:
  * >= 30 decisions for the (task_class, model) cell
  * downgrade on block_rate >= 0.40 / empty_rate >= 0.10 / error_rate >= 0.10
  * upgrade only on success_rate >= 0.80 and block_rate <= 0.05
  * change is exactly one level
  * model must be a tier candidate for that task class
  * max 2 changes per rolling 24h
  * never removes an axis; only changes a declared level
  * every change is audited

Usage:
  kev_recalibrate.py --dry-run
  kev_recalibrate.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import time
from collections import Counter
from pathlib import Path

import yaml

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
STATE = HERMES / "state" / "fleet"
HISTORY = STATE / "kev_history.json"
OVERLAY = STATE / "quality_outcome_overrides.yaml"
AUDIT = STATE / "quality_recalibration_audit.jsonl"
BENCH = BOT / "model_benchmarks.yaml"
TIERS = BOT / "model_tiers.yaml"
BANDS = BOT / "quality_bands.yaml"

LEVELS = {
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
TASK_AXIS = {
    "coding": "coding", "code_review": "reasoning", "reasoning": "reasoning",
    "math": "math", "data": "data_analysis", "plotting": "chart",
    "schematic_review": "schematic", "vision_general": "vision",
    "docs": "writing", "research": "research", "mechanical": "coding",
    "general": "reasoning",
}
MIN_SAMPLES = 30        # decisions seen (history has enough coverage)
MIN_RESOLVED = 10       # actually finished/failed; pending is not evidence
MAX_CHANGES = 2
DOWN_BLOCK = 0.40
DOWN_EMPTY = 0.10
DOWN_ERROR = 0.10
UP_SUCCESS = 0.80
UP_BLOCK = 0.05


def _load(path: Path, default):
    try:
        return yaml.safe_load(path.read_text()) or default
    except Exception:
        return default


def _audit_rows() -> list[dict]:
    if not AUDIT.exists():
        return []
    out = []
    for line in AUDIT.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _axis_current(model: str, axis: str, bench: dict, overlay: dict) -> str | None:
    ov = (overlay.get(model) or {}).get(axis)
    if ov in (LEVELS.get(axis) or ()):
        return ov
    entry = (bench.get("models") or {}).get(model) or {}
    key = {"coding": "coding_class"}.get(axis, axis)
    val = entry.get(key)
    if val is None and axis == "reasoning":
        val = "basic"
    return str(val) if val is not None else None


def _tier_universe(tiers: dict, task_class: str) -> set[str]:
    # Use the quality table's tier mapping when available; fall back to
    # capability_candidates.TASK_TIER.
    try:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine" / "src"))
        from capability_candidates import TASK_TIER  # type: ignore
        tier_name = TASK_TIER.get(task_class)
    except Exception:
        tier_name = None
    if not tier_name:
        return set()
    tier = ((tiers.get("tiers") or {}).get(tier_name)) or {}
    return set(tier.get("candidates") or []) | (
        {tier["fallback_model"]} if tier.get("fallback_model") else set())


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    apply = args.apply and not args.dry_run
    hist = _load(HISTORY, {}).get("history") or {}
    bench = _load(BENCH, {})
    tiers = _load(TIERS, {})
    overlay_doc = _load(OVERLAY, {}) or {}
    overlay = overlay_doc.get("axes") or {}
    recent = [r for r in _audit_rows()
              if float(r.get("ts") or 0) >= time.time() - 86400]
    changes_today = len(recent)
    proposals = []
    for task_class, models in hist.items():
        axis = TASK_AXIS.get(task_class)
        if axis not in LEVELS:
            continue
        universe = _tier_universe(tiers, task_class)
        for model, h in models.items():
            if int(h.get("decisions") or 0) < MIN_SAMPLES:
                continue
            if int(h.get("resolved") or 0) < MIN_RESOLVED:
                continue
            if universe and model not in universe:
                continue
            current = _axis_current(model, axis, bench, overlay)
            order = LEVELS[axis]
            if current not in order:
                continue
            idx = order.index(current)
            direction = None
            reason = None
            block = float(h.get("block_rate") or 0)
            empty = float(h.get("empty_rate") or 0)
            error = float(h.get("error_rate") or 0)
            success = float(h.get("success_rate") or 0)
            if block >= DOWN_BLOCK or empty >= DOWN_EMPTY or error >= DOWN_ERROR:
                direction = -1
                reason = (f"block={block} empty={empty} error={error} "
                          f"n={h.get('decisions')}")
            elif success >= UP_SUCCESS and block <= UP_BLOCK and idx < len(order) - 1:
                direction = +1
                reason = (f"success={success} block={block} "
                          f"n={h.get('decisions')}")
            if direction is None:
                continue
            new_idx = max(0, min(len(order) - 1, idx + direction))
            if new_idx == idx:
                continue
            proposals.append({
                "task_class": task_class, "model": model, "axis": axis,
                "from": current, "to": order[new_idx],
                "direction": direction, "reason": reason,
                "decisions": h.get("decisions"),
                "cost_source": h.get("cost_source"),
            })
    # cap per day, strongest evidence first
    proposals.sort(key=lambda p: -int(p.get("decisions") or 0))
    accepted = proposals[:max(0, MAX_CHANGES - changes_today)]
    if apply and accepted:
        for p in accepted:
            overlay.setdefault(p["model"], {})[p["axis"]] = p["to"]
            rec = {"ts": time.time(), **p, "applied": True}
            AUDIT.parent.mkdir(parents=True, exist_ok=True)
            with AUDIT.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        OVERLAY.parent.mkdir(parents=True, exist_ok=True)
        doc = {"version": 1, "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                       time.gmtime()),
               "source": "kev_history outcome overlay (auto-applied)",
               "axes": overlay}
        OVERLAY.write_text(yaml.safe_dump(doc, sort_keys=True))
    out = {"applied": bool(apply and accepted), "accepted": accepted,
           "proposed": proposals, "changes_today": changes_today,
           "overlay": str(OVERLAY)}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"proposed={len(proposals)} accepted={len(accepted)} "
              f"changes_today={changes_today} applied={bool(apply and accepted)}")
        for p in accepted:
            print(f"  {p['model']} {p['axis']} {p['from']}->{p['to']} "
                  f"({p['reason']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
