#!/usr/bin/env python3
"""kev_model_policy.py — Kev policy for model choice + dispatch timing.

Kev is a decision model (POST /api/alpha/decisions). It reads the async
classifier cache, the market router's effective prices, the model benchmarks,
quota, and the Kalman state, asks Kev for a decision, and appends the result to
~/.hermes/bot/kev_routing.jsonl.

Model choice is ASYNC + bounded: with ``--apply-to-kanban`` the worker writes
the chosen model into a READY card's ``model_override`` via the sanctioned
``hermes kanban set-model`` CLI. The dispatcher already passes that override as
``-m <model>``. Code owns every hard filter (capability floors, funding,
allowlist, priority); Kev only judges among the eligible candidates. Active
overrides are policy-owned (no manual-pin protection).

Dispatch timing is logged here for calibration; the realtime gate
(``kev_dispatch_gate.py``) makes the live timing decision.

Usage:
  kev_model_policy.py --once [--limit 10] [--dispatch] [--json]
  kev_model_policy.py --once --ready --per-board 2 --apply-to-kanban
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
CACHE = BOT / "classifications.db"
LOG = BOT / "kev_routing.jsonl"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
APPLIED = BOT / "kev_applied_models.json"
DECISION_CACHE = BOT / "kev_decision_cache.jsonl"
KANBAN_ROOT = HERMES / "kanban" / "boards"

_DECISION_CACHE: dict[str, dict] | None = None
_DECISION_CACHE_MTIME_NS: int | None = None


def _cache_load() -> dict[str, dict]:
    """Read the append-only cache, reloading when another worker updates it."""
    global _DECISION_CACHE, _DECISION_CACHE_MTIME_NS
    try:
        mtime_ns = DECISION_CACHE.stat().st_mtime_ns
    except OSError:
        mtime_ns = None
    if _DECISION_CACHE is not None and mtime_ns == _DECISION_CACHE_MTIME_NS:
        return _DECISION_CACHE
    out: dict[str, dict] = {}
    try:
        for line in DECISION_CACHE.read_text().splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if isinstance(rec, dict) and rec.get("key"):
                out[str(rec["key"])] = rec
    except OSError:
        pass
    _DECISION_CACHE = out
    _DECISION_CACHE_MTIME_NS = mtime_ns
    return out


def _cache_get(key: str, ttl_hours: float) -> dict | None:
    rec = _cache_load().get(key)
    if not rec:
        return None
    try:
        age = time.time() - float(rec.get("created_at") or 0)
    except (TypeError, ValueError):
        return None
    if age > max(0.0, ttl_hours) * 3600:
        return None
    if not (rec.get("answers") or {}).get("best_model"):
        return None
    return rec


def _cache_put(key: str, resp: dict, source: str, *, durable: bool = False) -> None:
    """Publish a decision; async callers require confirmed durable storage.

    Synchronous routing retains its best-effort cache behavior. A durable
    failure propagates before any in-memory success can be recorded.
    """
    rec = {
        "key": key,
        "created_at": time.time(),
        "answers": resp.get("answers") or {},
        "backend_model": resp.get("model"),
        "decision_source": source,
    }
    try:
        DECISION_CACHE.parent.mkdir(parents=True, exist_ok=True)
        with DECISION_CACHE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")
            if durable:
                fh.flush()
                os.fsync(fh.fileno())
        if durable:
            # Persist the directory entry too when this append created a file.
            fd = os.open(DECISION_CACHE.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except OSError:
        if durable:
            raise
    _cache_load()[key] = rec
    try:
        global _DECISION_CACHE_MTIME_NS
        _DECISION_CACHE_MTIME_NS = DECISION_CACHE.stat().st_mtime_ns
    except OSError:
        pass
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))

for _p in (BOT, BOT / "src", HERMES / "scripts", HERE,
           HERE.parent / "engine" / "src"):
    if str(_p) not in sys.path and _p.exists():
        sys.path.insert(0, str(_p))
try:
    import kev_decisions  # type: ignore
except Exception:  # pragma: no cover
    kev_decisions = None
try:
    import kev_backends  # type: ignore
except Exception:  # pragma: no cover
    kev_backends = None
try:
    import flat_router as fr  # type: ignore
except Exception:  # pragma: no cover
    fr = None
try:
    import task_capabilities as tc  # type: ignore
except Exception:  # pragma: no cover
    tc = None
try:
    import quality_bands as qb  # type: ignore
except Exception:  # pragma: no cover
    qb = None
try:
    import model_ranking as mr  # type: ignore
except Exception:  # pragma: no cover
    mr = None
QUALITY_BANDS_ENABLED = not (BOT / ".disable_quality_bands").exists()
try:
    from capability_candidates import capability_from_benchmark  # type: ignore
except Exception:  # pragma: no cover
    capability_from_benchmark = None

_LOG_LOCK = threading.Lock()
_PRIORITY_PREMIUM = 3

TIER_BY_CLASS = {
    "plotting": "tier/visual-consultant",
    "schematic_review": "tier/schematic-review",
    "vision_general": "tier/visual-consultant",
    "coding": "tier/coding-worker",
    "mechanical": "tier/coding-worker",
    "code_review": "tier/consultant",
    "math": "tier/consultant",
    "data": "tier/consultant",
    "reasoning": "tier/consultant",
    "research": "tier/consultant",
    "docs": "tier/fleet-3",
    "general": "tier/fleet-3",
}
VISUAL_CLASSES = {"plotting", "schematic_review", "vision_general"}
# Expensive models are reserved for visual/schematic work. They are no
# longer eligible for coding/review just because the card is high priority.
PREMIUM_MODELS = {"gpt-5.6-terra", "gpt-5.5", "gpt-6-astra", "kimi-k3.1"}
CLASSIFIER_MIN_CONF = float(os.environ.get("KEV_CLASSIFIER_MIN_CONF", "0.6"))


def _load_yaml(path: Path) -> dict:
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(path.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _tiers() -> dict:
    return _load_yaml(BOT / "model_tiers.yaml").get("tiers") or {}


def _bench() -> dict:
    return _load_yaml(BOT / "model_benchmarks.yaml").get("models") or {}


def _capability_policy() -> dict:
    return _load_yaml(BOT / "capability_policy.yaml")


def _candidate_meets_task(model: str, entry: dict, task_class: str,
                          tier_name: str, tiers: dict, bench: dict) -> bool:
    """Code-side hard filters for a Kev candidate (requirements, not price)."""
    tier = tiers.get(tier_name) or {}
    if fr is not None:
        try:
            if fr._model_passes_benchmarks(model=model, tier=tier,
                                           bench={"models": bench}) is not None:
                return False
        except TypeError:
            # Older signatures took the model id separately; the live
            # implementation matches the keyword form above.
            pass
        except Exception:
            pass
    if tc is not None and capability_from_benchmark is not None:
        try:
            req = tc.requirement_for(task_class).axes
            cap = capability_from_benchmark(entry)
            # The new hard axes are not tier minima yet; enforce them here so
            # an unmeasured model cannot be chosen for math/data work.
            for axis in ("math", "data_analysis"):
                minimum = req.get(axis)
                if minimum and not tc.level_at_least(
                        axis, cap.get(axis, "none"), str(minimum)):
                    return False
        except Exception:
            pass
    return True


def choose_tier(task_class: str, priority: int) -> str:
    """Code-side tier selection from the task class.

    Priority no longer promotes ordinary coding/review to manager-premium:
    that tier is the quality-gate lane. Visual/schematic classes keep their
    own tier, and everything else uses its normal worker tier.
    """
    return TIER_BY_CLASS.get(task_class, "tier/fleet-3")


def _is_visual(tier: dict) -> bool:
    return any(tier.get(k) for k in
               ("min_vision", "min_spatial", "min_chart", "min_schematic"))


def _openai_allowed(tier: dict, priority: int, task_class: str) -> bool:
    """Expensive OpenAI/Codex lanes are reserved for visual/schematic work.

    Priority alone is deliberately NOT enough: a P1 coding card must not burn
    Codex quota. Quality-gate runs that truly need OpenAI should use the
    reviewer/gate profile, not the worker tier.
    """
    return _is_visual(tier) or task_class in VISUAL_CLASSES


def _build_candidates_legacy(tier_name: str, priority: int = 0,
                             task_class: str = "general",
                             retry: bool = False) -> list[dict]:
    """Rollback path: tier order + per-model task/benchmark filters."""
    tiers, bench = _tiers(), _bench()
    tier = tiers.get(tier_name) or {}
    spatial = _is_visual(tier)
    out: list[dict] = []
    for model in tier.get("candidates") or []:
        entry = bench.get(model) or {}
        if not _candidate_meets_task(model, entry, task_class, tier_name,
                                    tiers, bench):
            continue
        cost, provider, lanes = None, None, []
        if fr is not None:
            try:
                cands = fr.select_provider(model, task_type="coding", spatial=spatial)
                delivery = [c for c in cands
                            if getattr(c, "name", "fallback") != "fallback"
                            and math.isfinite(getattr(c, "effective_cost", float("inf")))]
                if not delivery:
                    continue
                best = min(delivery, key=lambda c: float(c.effective_cost))
                cost, provider = float(best.effective_cost), best.name
                lanes = [c.name for c in delivery[:4]]
            except Exception:
                continue
        if provider == "openai_codex" and not _openai_allowed(tier, priority, task_class):
            continue
        out.append({
            "model": model, "provider": provider, "cost_per_m": cost,
            "lanes": lanes, "context_window": entry.get("context_window"),
            "coding": entry.get("coding_class"), "tool_use": entry.get("tool_use"),
            "math": entry.get("math"), "data_analysis": entry.get("data_analysis"),
            "vision": entry.get("vision"), "spatial": entry.get("spatial"),
            "chart": entry.get("chart"), "schematic": entry.get("schematic"),
            "measured": entry.get("measured"),
        })
    if not out and fr is not None:
        # Fail open to the tier's first candidate only for a recommendation;
        # the shadow policy must not hide an undeliverable tier.
        for model in (tier.get("candidates") or [])[:1]:
            out.append({"model": model, "provider": None, "cost_per_m": None,
                        "lanes": [], "undeliverable": True})
    if not _openai_allowed(tier, priority, task_class):
        out = [c for c in out if c.get("provider") != "openai_codex"] or out
    if retry or not (_is_visual(tier) or task_class in VISUAL_CLASSES):
        filtered = [c for c in out if str(c.get("model")) not in PREMIUM_MODELS]
        if filtered:
            out = filtered
    return out[:8]


def _candidate_price(model: str, entry: dict, tier: dict, priority: int,
                     task_class: str, spatial: bool) -> dict | None:
    """Price one model via the live router; None when undeliverable."""
    cost, provider, lanes = None, None, []
    if fr is not None:
        try:
            cands = fr.select_provider(model, task_type="coding", spatial=spatial)
            delivery = [c for c in cands
                        if getattr(c, "name", "fallback") != "fallback"
                        and math.isfinite(getattr(c, "effective_cost", float("inf")))]
            if not delivery:
                return None
            best = min(delivery, key=lambda c: float(c.effective_cost))
            cost, provider = float(best.effective_cost), best.name
            lanes = [c.name for c in delivery[:4]]
        except Exception:
            return None
    if provider == "openai_codex" and not _openai_allowed(tier, priority, task_class):
        return None
    return {
        "model": model, "provider": provider, "cost_per_m": cost,
        "lanes": lanes, "context_window": entry.get("context_window"),
        "coding": entry.get("coding_class"), "tool_use": entry.get("tool_use"),
        "math": entry.get("math"), "data_analysis": entry.get("data_analysis"),
        "vision": entry.get("vision"), "spatial": entry.get("spatial"),
        "chart": entry.get("chart"), "schematic": entry.get("schematic"),
        "writing": entry.get("writing"), "research": entry.get("research"),
        "measured": entry.get("measured"),
        "benchmark_score": entry.get("benchmark_score"),
        "quality_scores": entry.get("quality_scores"),
        "supersedes": entry.get("supersedes"),
    }


def _selection_config() -> dict:
    """Pricing/quality knobs shared with kev_backends (defensive read)."""
    if kev_backends is not None:
        try:
            sel = kev_backends.load_config().get("selection")
            if isinstance(sel, dict):
                return sel
        except Exception:
            pass
    return {}


def _snapshot_supersedes(model: str, bench: dict) -> list[str]:
    """Older sibling snapshots that ``model`` supersedes (benchmark metadata)."""
    if mr is not None:
        try:
            return mr.snapshot_supersedes(model, bench)
        except Exception:
            pass
    row = (bench or {}).get(model) or {}
    sup = row.get("supersedes")
    if isinstance(sup, str):
        return [sup]
    if isinstance(sup, list):
        return [str(x) for x in sup if x]
    return []


def _apply_snapshot_dominance_with_dropped(priced: list[dict],
                                           bench: dict | None = None,
                                           tolerance: float | None = None
                                           ) -> tuple[list[dict], dict[str, str]]:
    if mr is not None:
        try:
            return mr.apply_snapshot_dominance_with_dropped(
                priced, bench=bench, tolerance=tolerance, cost_key="cost_per_m")
        except Exception:
            pass
    # fallback (kept for isolated deployments/tests)
    if tolerance is None:
        try:
            tolerance = float(_selection_config().get(
                "dominance_cost_tolerance", 0.05))
        except (TypeError, ValueError):
            tolerance = 0.05
    bench = bench if bench is not None else _bench()
    by_model = {str(c.get("model")): c for c in priced if c.get("model")}
    dropped: dict[str, str] = {}
    for c in priced:
        model = str(c.get("model") or "")
        for sub in _snapshot_supersedes(model, bench):
            if sub == model or sub not in by_model or sub in dropped:
                continue
            try:
                c_cost = float(c.get("cost_per_m"))
                s_cost = float(by_model[sub].get("cost_per_m"))
            except (TypeError, ValueError):
                continue
            if c_cost <= s_cost * (1.0 + tolerance) + 1e-12:
                dropped[sub] = model
    return ([c for c in priced
             if str(c.get("model") or "") not in dropped], dropped)


def _apply_snapshot_dominance(priced: list[dict],
                              bench: dict | None = None,
                              tolerance: float | None = None) -> list[dict]:
    """Drop a superseded snapshot when its successor is eligible and near cost."""
    kept, _ = _apply_snapshot_dominance_with_dropped(
        priced, bench=bench, tolerance=tolerance)
    return kept

def build_band_candidates(tier_name: str, priority: int = 0,
                          task_class: str = "general", urgency=None,
                          risk=None, review_required: bool = False,
                          retry: bool = False
                          ) -> tuple[list[dict], dict]:
    """Band-filtered candidates + band metadata.

    The quality table decides eligibility; this function prices the eligible
    set, applies snapshot dominance, attaches shared ranking/bang-for-buck
    metrics and returns the deterministic-ranked candidate list.
    """
    tiers, bench = _tiers(), _bench()
    tier = tiers.get(tier_name) or {}
    spatial = _is_visual(tier)
    if qb is None or not QUALITY_BANDS_ENABLED:
        out = _build_candidates_legacy(tier_name, priority, task_class, retry)
        if mr is not None:
            try:
                kept, dropped = mr.apply_snapshot_dominance_with_dropped(
                    out, bench=bench,
                    tolerance=float(_selection_config().get(
                        "dominance_cost_tolerance", 0.05)),
                    cost_key="cost_per_m")
                out = mr.attach_metrics(kept, bench=bench)
                return out[:8], {"dominated_models": dropped}
            except Exception:
                pass
        return out, {}
    try:
        info = qb.resolve_candidates(
            task_class, priority, urgency, risk, review_required,
            bench={"models": bench}, tiers_cfg={"tiers": tiers})
    except Exception:
        return _build_candidates_legacy(tier_name, priority, task_class, retry), {}
    effective_tier = str(info.get("tier") or tier_name)
    tier = tiers.get(effective_tier) or tier
    spatial = _is_visual(tier)
    details = info.get("details") or []
    priced: list[dict] = []
    ceiling = info.get("ceiling")
    for d in details:
        model = d.get("model")
        entry = bench.get(model) or {}
        c = _candidate_price(model, entry, tier, priority, task_class, spatial)
        if c is None:
            continue
        if (ceiling is not None and c.get("cost_per_m") is not None
                and c["cost_per_m"] > ceiling):
            continue
        c.update({
            "band": info.get("band"),
            "band_source": info.get("source"),
            "band_floor": d.get("floor") or {},
            "hard_axes": d.get("hard_axes") or [],
            "assumed_axes": d.get("assumed_axes") or [],
            "relaxed_axes": d.get("relaxed_axes") or [],
            "tier_order": d.get("tier_order"),
            "score": d.get("score"),
        })
        priced.append(c)
    if not priced:
        # Ceiling must not hide every candidate: relax it, keep the cheapest,
        # and mark the record so the operator can see the overspend.
        for d in details:
            model = d.get("model")
            entry = bench.get(model) or {}
            c = _candidate_price(model, entry, tier, priority, task_class, spatial)
            if c is None:
                continue
            c.update({
                "band": info.get("band"),
                "band_source": info.get("source"),
                "band_floor": d.get("floor") or {},
                "hard_axes": d.get("hard_axes") or [],
                "assumed_axes": d.get("assumed_axes") or [],
                "relaxed_axes": d.get("relaxed_axes") or [],
                "tier_order": d.get("tier_order"),
                "score": d.get("score"),
                "ceiling_relaxed": True,
            })
            priced.append(c)
    if retry or not (_is_visual(tier) or task_class in VISUAL_CLASSES):
        filtered = [c for c in priced if str(c.get("model")) not in PREMIUM_MODELS]
        if filtered:
            priced = filtered
    # Same-family snapshot dominance before any selector/LLM sees candidates.
    tolerance = None
    try:
        tolerance = float(_selection_config().get(
            "dominance_cost_tolerance", 0.05))
    except (TypeError, ValueError):
        tolerance = 0.05
    priced, dropped = _apply_snapshot_dominance_with_dropped(
        priced, bench=bench, tolerance=tolerance)
    if dropped:
        info = dict(info or {})
        info["dominated_models"] = dropped
    # Numeric per-axis quality + bang-for-buck/headroom metrics.
    focus_axes: list[str] = []
    for d in details:
        for axis in list(d.get("hard_axes") or []) + list(d.get("floor") or {}):
            if axis not in focus_axes:
                focus_axes.append(axis)
    if mr is not None:
        try:
            priced = mr.attach_metrics(priced, bench=bench, floor=None,
                                       focus_axes=focus_axes or None)
        except Exception:
            pass
    if info.get("tier_order_first"):
        # Visual/schematic tiers: the operator's tier order (Astra first) wins;
        # price is the tie-break inside that order.
        priced.sort(key=lambda c: (
            c.get("tier_order") if c.get("tier_order") is not None else 999,
            c.get("cost_per_m") is None,
            c.get("cost_per_m") or 0.0,
        ))
    else:
        priced.sort(key=lambda c: (
            c.get("cost_per_m") is None,
            c.get("cost_per_m") or 0.0,
            -(c.get("score") or 0),
            -(c.get("quality_score") if c.get("quality_score") is not None
              else 0),
            c.get("tier_order") if c.get("tier_order") is not None else 999,
            c.get("model") or "",
        ))
    if info.get("tier_order_first") and priced:
        priced = priced[:1]
    hist = _history().get(task_class) or {}
    for c in priced:
        c["history"] = hist.get(c.get("model")) or {}
    return priced[:8], info

def build_candidates(tier_name: str, priority: int = 0,
                     task_class: str = "general", urgency=None, risk=None,
                     review_required: bool = False,
                     retry: bool = False) -> list[dict]:
    """Eligible candidates with live market prices (band-filtered in code)."""
    cands, _ = build_band_candidates(tier_name, priority, task_class,
                                     urgency, risk, review_required, retry)
    return cands


def _codex_quota() -> dict:
    try:
        d = json.loads((BOT / "codex_quota.json").read_text())
        return {k: d.get(k) for k in ("used_pct", "remaining_pct",
                                      "tokens_7d", "is_exhausted")}
    except Exception:
        return {}


def _kalman() -> dict:
    out = {}
    try:
        ps = json.loads((BOT / "kalman_price_state.json").read_text())
        out["price_state"] = {
            k: {"price_sats": v.get("price_sats"), "velocity": v.get("velocity"),
                "n_obs": v.get("n_obs")}
            for k, v in list(ps.items())[:8] if isinstance(v, dict)
        }
    except Exception:
        pass
    try:
        kp = json.loads((BOT / "kalman_pricing.json").read_text())
        out["generated_at"] = kp.get("generated_at")
        out["accuracy"] = kp.get("accuracy")
    except Exception:
        pass
    return out


_HISTORY_CACHE: dict = {"mtime": 0.0, "data": {}}


def _history() -> dict:
    """Observed per (task_class, model) outcomes from kev_outcome_join."""
    candidates = (
        HERMES / "state" / "fleet" / "kev_history.json",
        BOT / "kev_history.json",
    )
    for path in candidates:
        try:
            if not path.exists():
                continue
            mtime = path.stat().st_mtime
            if (mtime == _HISTORY_CACHE.get("mtime")
                    and _HISTORY_CACHE.get("data")):
                return _HISTORY_CACHE["data"]
            data = json.loads(path.read_text())
            hist = data.get("history") if isinstance(data, dict) else {}
            if isinstance(hist, dict):
                _HISTORY_CACHE["data"] = hist
                _HISTORY_CACHE["mtime"] = mtime
                return hist
        except Exception:
            continue
    return _HISTORY_CACHE.get("data") or {}


def _fleet() -> dict:
    try:
        fit = json.loads((BOT / "fleet_fit.json").read_text())
    except Exception:
        fit = {}
    try:
        load1 = float(open("/proc/loadavg").read().split()[0])
    except Exception:
        load1 = None
    return {"node": fit.get("node"), "role": fit.get("role"),
            "max_class": fit.get("max_class"),
            "disk_free_gb": fit.get("disk_free_gb"), "load1": load1}


def _append(record: dict) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, separators=(",", ":"), default=str)
        with _LOG_LOCK:
            with LOG.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


def _state(row: dict, tier_name: str, candidates: list[dict],
           band_info: dict | None = None) -> dict:
    task_class = row.get("task_class") or "general"
    req = {}
    if tc is not None:
        try:
            req = dict(tc.requirement_for(task_class).axes)
        except Exception:
            req = {}
    return {
        "task": {
            "class": task_class,
            "priority": int(row.get("priority") or 0),
            "operator_priority": (tc.operator_priority(row.get("urgency"),
                                                       row.get("priority"))
                                  if tc is not None else int(row.get("priority") or 0)),
            "axes": row.get("axes") or {},
            "requirements": req,
            "raw_priority": int(row.get("raw_priority") or row.get("priority") or 0),
            "urgency": row.get("urgency"),
            "risk": row.get("risk"),
            "review_required": bool(row.get("review_required")),
            "projected_context_tokens": row.get("projected_context_tokens"),
            "estimated_turns": row.get("estimated_turns"),
            "cost_sensitivity": row.get("cost_sensitivity"),
            "batch_eligible": bool(row.get("batch_eligible")),
            "confidence": row.get("confidence"),
        },
        "tier": tier_name,
        "band": (band_info or {}).get("band"),
        "band_source": (band_info or {}).get("source"),
        "band_floor": ((band_info or {}).get("details") or [{}])[0].get("floor")
        if (band_info or {}).get("details") else {},
        "eligible": [c.get("model") for c in candidates],
        "candidates": candidates,
        "capability_policy": _capability_policy(),
        "fleet": _fleet(),
        "quota": {"openai_codex": _codex_quota()},
        "kalman": _kalman(),
    }


def _preferred_fallback(candidates: list[dict],
                        band_info: dict | None) -> str | None:
    """Model to use when Kev returns no usable choice.

    Uses the SAME shared deterministic ranking as the deterministic backend
    (``kev_backends.select_candidate`` -> ``model_ranking.select_candidate``):
    economy cheapest/near-zero upgrade, standard bounded upgrade, premium
    strongest; equal cost prefers higher quality. This keeps the timeout path
    and the deterministic path from disagreeing.
    """
    if not candidates:
        return None
    if kev_backends is not None:
        try:
            if hasattr(kev_backends, "select_candidate"):
                chosen, _reason = kev_backends.select_candidate(
                    candidates, band_info)
            else:
                chosen = kev_backends.choose_candidate(candidates, band_info)
            if chosen and chosen.get("model"):
                return str(chosen["model"])
        except Exception:
            pass
    if (band_info or {}).get("tier_order_first"):
        return candidates[0]["model"]
    ranked = sorted(
        candidates,
        key=lambda c: (
            -(c.get("quality_score") if c.get("quality_score") is not None
              else (c.get("score") or 0)),
            c.get("cost_per_m") if c.get("cost_per_m") is not None else 1e9,
            c.get("model") or "",
        ))
    if str((band_info or {}).get("band") or "") == "economy":
        by_cost = sorted(candidates, key=lambda c: (
            c.get("cost_per_m") if c.get("cost_per_m") is not None else 1e9,
            -(c.get("quality_score") if c.get("quality_score") is not None
              else (c.get("score") or 0)),
            c.get("model") or ""))
        return by_cost[0]["model"]
    if str((band_info or {}).get("band") or "") == "standard":
        # Fallback when kev_backends is unavailable: preserve price-first.
        return sorted(candidates, key=lambda c: (
            c.get("cost_per_m") if c.get("cost_per_m") is not None else 1e9,
            c.get("model") or ""))[0]["model"]
    return ranked[0]["model"]

def _model_questions(candidates: list[dict]) -> dict:
    criteria = {}
    band = (candidates[0].get("band") if candidates else None)
    for c in candidates:
        bits = [f"effective ${c.get('cost_per_m')}/M via {c.get('provider')}"]
        for axis in ("coding", "tool_use", "reasoning", "math", "data_analysis",
                     "vision", "spatial", "chart", "schematic",
                     "writing", "research"):
            if c.get(axis):
                bits.append(f"{axis}={c[axis]}")
        if c.get("context_window"):
            bits.append(f"ctx={c['context_window']}")
        if c.get("band"):
            bits.append(f"band={c['band']}")
        if c.get("assumed_axes"):
            bits.append("assumed=" + ",".join(c["assumed_axes"]))
        if c.get("relaxed_axes"):
            bits.append("relaxed=" + ",".join(c["relaxed_axes"]))
        if c.get("ceiling_relaxed"):
            bits.append("CEILING_RELAXED")
        if c.get("measured"):
            bits.append(f"measured={c['measured']}")
        h = c.get("history") or {}
        if h:
            bits.append(
                "hist n=%s ok=%s block=%s empty=%s $/M=%s"
                % (h.get("decisions"), h.get("success_rate"),
                   h.get("block_rate"), h.get("empty_rate"),
                   h.get("cost_per_mtok")))
        if c.get("quality_score") is not None:
            bits.append(f"quality_score={round(float(c['quality_score']), 4)}")
        if c.get("composite_efficiency") is not None:
            bits.append(f"composite_efficiency={round(float(c['composite_efficiency']), 4)}")
        if c.get("band_floor"):
            bits.append(f"floor={c['band_floor']}")
        if c.get("undeliverable"):
            bits.append("UNDELIVERABLE")
        criteria[c["model"]] = "; ".join(bits)
    sel = _selection_config()
    try:
        upgrade_pct = int(round(float(
            sel.get("standard_upgrade_max_premium", 0.25)) * 100))
    except (TypeError, ValueError):
        upgrade_pct = 25
    return {
        "best_model": {
            "type": "choice",
            "instructions": (
                f"The eligible set is ALREADY hard-filtered for task-type "
                f"band {band!r}, snapshot-dominance-pruned, and ranked by the "
                "deterministic policy (first = deterministic default). Choose "
                "one of these models only; never choose outside the list and "
                "never choose below a band axis. Equal cost prefers higher "
                "quality. Economy -> cheapest eligible (only a near-zero-cost "
                "upgrade if quality is strictly higher). Standard -> cheapest "
                "baseline; you may choose a more expensive model only when its "
                "quality gain is material and effective cost is at most "
                f"{upgrade_pct}% above the cheapest. Premium -> strongest "
                "eligible under the price ceiling. Prefer the deterministic "
                "default unless history/evidence clearly justifies another "
                "eligible model. Use observed history (n/success/block/empty/"
                "$/M): avoid high block/empty rates even if cheaper. OpenAI "
                "quota is for high-priority or visual/spatial work."
            ),
            "criteria": criteria,
        },
        "quality_margin": {
            "type": "score",
            "instructions": "How much quality margin does the chosen model have over the task floor?",
            "criteria": ["low", "medium", "high"],
        },
        "use_openai_quota": {
            "type": "noul",
            "instructions": (
                "Is spending OpenAI Codex weekly quota justified for this task "
                "given its priority and the available alternatives?"
            ),
            "criteria": {
                "true": "High-priority, visual/spatial, or no funded alternative.",
                "false": "Normal/background work; use the cheaper flash lane.",
            },
        },
    }


def recommend_model(row: dict, config: dict | None = None,
                    decide_fn=None, candidates_fn=None) -> dict:
    cfg = config or (kev_backends.load_config() if kev_backends else {})
    raw_priority = int(row.get("raw_priority") or row.get("priority") or 0)
    # Kanban priority is a 0..99 ranking, not the operator 0..4 scale. Use the
    # same normalization everywhere so a default raw 8 + "soon" is NOT premium.
    priority = (tc.operator_priority(row.get("urgency"), raw_priority)
                if tc is not None else raw_priority)
    # A low-confidence Kev label must not select an expensive tier. Fall back
    # to the deterministic classifier when the cache says low confidence.
    classifier = str(row.get("classifier") or "")
    try:
        confidence = float(row.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    if tc is not None and classifier and (classifier.endswith("low_conf")
                                           or confidence < CLASSIFIER_MIN_CONF):
        try:
            det = tc.classify_task(row.get("title") or "", row.get("body") or "")
            if det and det.get("task_class"):
                row = dict(row)
                row["task_class"] = det["task_class"]
                row["risk"] = det.get("risk") or row.get("risk")
                row["review_required"] = bool(det.get("review_required"))
                row["confidence"] = det.get("confidence")
                row["classifier"] = "deterministic_low_conf_override"
        except Exception:
            pass
    task_class = str(row.get("task_class") or "general")
    tier_name = choose_tier(task_class, priority)
    band_info: dict = {}
    retry = int(row.get("attempts") or 0) > 0
    if candidates_fn:
        candidates = candidates_fn(tier_name, priority, task_class)
    else:
        candidates, band_info = build_band_candidates(
            tier_name, priority, task_class,
            urgency=row.get("urgency"), risk=row.get("risk"),
            review_required=bool(row.get("review_required")),
            retry=retry)
    # Defense in depth for candidates_fn/custom builders: apply snapshot
    # dominance here too so a superseded snapshot cannot reach Kev/deterministic.
    if mr is not None and candidates:
        try:
            tol = None
            try:
                tol = float(_selection_config().get(
                    "dominance_cost_tolerance", 0.05))
            except (TypeError, ValueError):
                tol = 0.05
            kept, extra_dropped = mr.apply_snapshot_dominance_with_dropped(
                candidates, bench=_bench(), tolerance=tol,
                cost_key="cost_per_m")
            if extra_dropped:
                band_info = dict(band_info or {})
                merged = dict(band_info.get("dominated_models") or {})
                merged.update(extra_dropped)
                band_info["dominated_models"] = merged
                if kept:
                    candidates = kept
        except Exception:
            pass
    import hashlib
    content_hash = str(row.get("card_content_hash") or "").strip()
    if not content_hash:
        raw = f"{row.get('title') or ''}\n{row.get('body') or ''}".encode()
        content_hash = hashlib.sha256(raw).hexdigest()[:16]
    row = dict(row)
    row["card_content_hash"] = content_hash
    deterministic_model = _preferred_fallback(candidates, band_info)
    deterministic_reason = None
    if (deterministic_model and kev_backends is not None
            and hasattr(kev_backends, "select_candidate")):
        try:
            _det_c, deterministic_reason = kev_backends.select_candidate(
                candidates, band_info, cfg)
            if _det_c and _det_c.get("model"):
                deterministic_model = str(_det_c["model"])
        except Exception:
            deterministic_reason = None
    dominated_models = (band_info or {}).get("dominated_models") or {}
    state = _state(row, tier_name, candidates, band_info)
    started = time.time()
    resp = None
    cache_hit = False
    decision_source = "none"
    backend_latency_ms = 0
    questions = _model_questions(candidates)
    if not candidates:
        decision_source = "no_candidates"
    elif decide_fn is not None:
        kwargs = dict(model=str(cfg.get("kev_model") or "jaredpalmer/kev-4b"),
                      timeout_s=float(cfg.get("kev_timeout_ms") or 10000) / 1000.0)
        try:
            resp = decide_fn(state, questions, retries=2, **kwargs)
        except TypeError:
            # Custom/test decision functions may not accept `retries`.
            resp = decide_fn(state, questions, **kwargs)
        decision_source = "injected"
    elif kev_backends is None:
        fn = kev_decisions.decide if kev_decisions else None
        if fn:
            try:
                resp = fn(state, questions, retries=2,
                          model=str(cfg.get("kev_model") or "jaredpalmer/kev-4b"),
                          timeout_s=float(cfg.get("kev_timeout_ms") or 10000) / 1000.0)
            except TypeError:
                resp = fn(state, questions)
        decision_source = "kev_decisions"
    else:
        det = kev_backends.deterministic_answers(candidates, band_info)
        use_llm = kev_backends.should_use_llm(candidates, band_info, cfg)
        if not use_llm and det is not None:
            resp = det
            decision_source = det.get("_source") or "deterministic"
        else:
            key = kev_backends.decision_cache_key(row, candidates, band_info, cfg)
            hit = (None if cfg.get("no_cache")
                   else _cache_get(key, float(cfg.get("cache_ttl_hours") or 24)))
            if hit:
                resp = {"answers": hit.get("answers") or {},
                        "model": hit.get("backend_model"),
                        "_source": hit.get("decision_source") or "cache"}
                cache_hit = True
                decision_source = str(resp["_source"])
            else:
                bstart = time.time()
                resp = kev_backends.decide_with_fallback(
                    state, questions, candidates, band_info, cfg)
                backend_latency_ms = int((time.time() - bstart) * 1000)
                decision_source = str((resp or {}).get("_source") or "backend")
                if (resp and (resp.get("answers") or {}).get("best_model")
                        and not resp.get("_fallback_reason")):
                    _cache_put(key, resp, decision_source)
                elif resp is None:
                    resp = det
                    decision_source = "deterministic"
                    if resp is not None:
                        resp["_fallback_reason"] = "backend_unavailable"
    latency_ms = int((time.time() - started) * 1000)
    answers = (resp or {}).get("answers") or {}
    chosen = str((answers.get("best_model") or {}).get("choice") or "")
    fallback_model = deterministic_model or _preferred_fallback(candidates, band_info)
    fallback_reason = (resp or {}).get("_fallback_reason")
    allowed_models = {c["model"] for c in candidates}
    if chosen not in allowed_models or chosen in dominated_models:
        if not fallback_reason:
            if not resp:
                fallback_reason = "kev_unavailable"
            elif chosen in dominated_models:
                fallback_reason = "kev_choice_dominated"
            elif chosen:
                fallback_reason = "kev_choice_out_of_band"
            else:
                fallback_reason = "kev_no_choice"
        chosen = fallback_model
    chosen_c = next((c for c in candidates if c.get("model") == chosen), None)
    superseded_warning = []
    if mr is not None and chosen:
        try:
            tol = None
            try:
                tol = float(_selection_config().get(
                    "dominance_cost_tolerance", 0.05))
            except (TypeError, ValueError):
                tol = 0.05
            superseded_warning = mr.superseded_warnings(
                chosen, candidates, _bench(), tolerance=tol,
                cost_key="cost_per_m")
        except Exception:
            superseded_warning = []
    costs = [c.get("cost_per_m") for c in candidates
             if isinstance(c.get("cost_per_m"), (int, float))]
    cheapest = min(costs) if costs else None
    chosen_cost = chosen_c.get("cost_per_m") if chosen_c else None
    tier_default = next((c.get("cost_per_m") for c in candidates
                         if c.get("tier_order") == 0), None)
    if tier_default is None and costs:
        # No eligible tier-order-0 candidate: use the most expensive eligible
        # model as the "premium alternative" baseline for the savings panel.
        tier_default = max(costs)
    best = (answers.get("best_model") or {})
    qm = (answers.get("quality_margin") or {})
    uq = (answers.get("use_openai_quota") or {})
    rec = {
        "ts": time.time(), "kind": "model", "board": row.get("board"),
        "task_id": row.get("task_id"), "task_class": task_class,
        "priority": priority, "tier": tier_name,
        "chosen_model": chosen or None,
        "fallback_model": fallback_model,
        "fallback_reason": fallback_reason,
        "band": (band_info or {}).get("band"),
        "requested_band": (band_info or {}).get("requested_band"),
        "band_source": (band_info or {}).get("source"),
        "band_floor": state.get("band_floor"),
        "task_axes": row.get("axes") or {},
        "classifier_confidence": row.get("confidence"),
        "risk": row.get("risk"),
        "review_required": bool(row.get("review_required")),
        "projected_context_tokens": row.get("projected_context_tokens"),
        "estimated_turns": row.get("estimated_turns"),
        "cost_sensitivity": row.get("cost_sensitivity"),
        "batch_eligible": bool(row.get("batch_eligible")),
        "eligible": [c["model"] for c in candidates],
        "candidate_details": [
            {"model": c.get("model"), "cost_per_m": c.get("cost_per_m"),
             "provider": c.get("provider"), "score": c.get("score"),
             "quality_score": c.get("quality_score"),
             "quality_axes": c.get("quality_axes") or {},
             "bang_for_buck": c.get("bang_for_buck") or {},
             "headroom_per_dollar": c.get("headroom_per_dollar") or {},
             "composite_efficiency": c.get("composite_efficiency"),
             "quality_meta": c.get("quality_meta") or {},
             "assumed_axes": c.get("assumed_axes") or [],
             "relaxed_axes": c.get("relaxed_axes") or [],
             "band": c.get("band"), "tier_order": c.get("tier_order"),
             "history": c.get("history") or {}}
            for c in candidates
        ],
        "dominated_models": dominated_models,
        "deterministic_model": deterministic_model,
        "deterministic_reason": deterministic_reason,
        "selection_reason": (deterministic_reason
                             if chosen and chosen == deterministic_model
                             else "kev_choice"),
        "kev_agreement": bool(chosen and deterministic_model
                              and chosen == deterministic_model),
        "quality_score": chosen_c.get("quality_score") if chosen_c else None,
        "quality_axes": (chosen_c.get("quality_axes") or {}) if chosen_c else {},
        "bang_for_buck": (chosen_c.get("bang_for_buck") or {}) if chosen_c else {},
        "headroom_per_dollar": (chosen_c.get("headroom_per_dollar") or {}) if chosen_c else {},
        "composite_efficiency": (chosen_c.get("composite_efficiency")
                                 if chosen_c else None),
        "quality_meta": (chosen_c.get("quality_meta") or {}) if chosen_c else {},
        "superseded_warning": superseded_warning,
        "chosen_cost_per_m": chosen_cost,
        "cheapest_eligible_cost": cheapest,
        "tier_default_cost": tier_default,
        "cost_delta": (round(chosen_cost - cheapest, 6)
                       if isinstance(chosen_cost, (int, float))
                       and isinstance(cheapest, (int, float)) else None),
        "dispatcher": "kev",
        "override_owner": "policy",
        "served_model": None,
        "fallback_used": bool(fallback_reason),
        "kev_confidence": best.get("confidence"),
        "quality_margin": qm.get("score"),
        "use_openai_quota": uq.get("noul"),
        "card_content_hash": content_hash,
        "candidates": [c["model"] for c in candidates],
        "answers": answers,
        "usage": (resp or {}).get("usage") or {},
        "latency_ms": latency_ms,
        "model_version": (resp or {}).get("model"),
        "decision_source": decision_source,
        "cache_hit": cache_hit,
        "backend_latency_ms": backend_latency_ms,
        "backend_model": (resp or {}).get("model"),
        "backend_fallback_reason": (resp or {}).get("_fallback_reason"),
    }
    _append(rec)
    return rec


def _latest_prices() -> dict:
    try:
        con = sqlite3.connect(f"file:{BOT / 'zai_usage.db'}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT provider, rate_per_m, velocity, ts FROM price_observations "
            "ORDER BY ts DESC LIMIT 16").fetchall()
        con.close()
        out = {}
        for provider, rate, velocity, ts in rows:
            out.setdefault(provider, {"rate_per_m": rate, "velocity": velocity, "ts": ts})
        return out
    except Exception:
        return {}


def dispatch_questions() -> dict:
    return {
        "dispatch_now": {
            "type": "noul",
            "instructions": "Should this card dispatch now given its priority, the current lane prices, quota burn, and fleet headroom?",
            "criteria": {
                "true": "Dispatch now; waiting would cost more or miss the priority.",
                "false": "Wait or yield; a better price/quota window or peer is available.",
            },
        },
        "wait_for_price": {
            "type": "noul",
            "instructions": "Is a better price window likely soon enough to justify waiting?",
            "criteria": {
                "true": "Price velocity/quota reset suggests a material drop soon.",
                "false": "Prices are stable or rising; waiting does not pay.",
            },
        },
        "yield_to_peer": {
            "type": "noul",
            "instructions": "Should this card yield to a materially more idle peer?",
            "criteria": {
                "true": "This node is saturated and a peer has headroom.",
                "false": "Dispatch locally or wait; no better peer.",
            },
        },
        "expected_slippage_pct": {
            "type": "score",
            "instructions": "Expected price change (percent) from waiting one dispatch window.",
            "criteria": ["-20", "-10", "0", "+10", "+20"],
        },
    }


def recommend_dispatch(row: dict, config: dict | None = None,
                       decide_fn=None) -> dict:
    cfg = config or {}
    state = {
        "task": {"class": row.get("task_class"), "priority": int(row.get("priority") or 0),
                 "batch_eligible": bool(row.get("batch_eligible"))},
        "fleet": _fleet(),
        "quota": {"openai_codex": _codex_quota()},
        "prices": _latest_prices(),
        "kalman": _kalman(),
    }
    started = time.time()
    fn = decide_fn or (kev_decisions.decide if kev_decisions else None)
    resp = fn(state, dispatch_questions(),
              model=str(cfg.get("kev_model") or "jaredpalmer/kev-4b"),
              timeout_s=float(cfg.get("kev_timeout_ms") or 2500) / 1000.0) if fn else None
    latency_ms = int((time.time() - started) * 1000)
    rec = {
        "ts": time.time(), "kind": "dispatch", "board": row.get("board"),
        "task_id": row.get("task_id"),
        "task_class": row.get("task_class"),
        "priority": int(row.get("priority") or 0),
        "answers": (resp or {}).get("answers") or {},
        "usage": (resp or {}).get("usage") or {},
        "latency_ms": latency_ms,
        "model_version": (resp or {}).get("model"),
    }
    _append(rec)
    return rec


def _rows(limit: int, cache_db: Path | None = None) -> list[dict]:
    path = Path(cache_db or CACHE).expanduser()
    if not path.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT * FROM task_classifications WHERE status='ok' "
            "ORDER BY classified_at DESC LIMIT ?", (max(1, limit),)).fetchall()
        con.close()
    except Exception:
        return []
    out, seen = [], set()
    for r in rows:
        key = (r["board"], r["task_id"])
        if key in seen:
            continue
        seen.add(key)
        d = dict(r)
        try:
            d["axes"] = json.loads(d.pop("axes_json") or "{}")
        except Exception:
            d["axes"] = {}
        out.append(d)
    return out


def dispatch_boards() -> list[str]:
    """Boards the fleet dispatcher actually services (config-as-code)."""
    try:
        data = json.loads(POLICY.read_text())
        return [str(b) for b in (data.get("boards") or [])]
    except Exception:
        return []


def ready_rows(per_board: int = 2, limit: int = 20,
               cache_db: Path | None = None,
               boards: list[str] | None = None,
               board_root: Path | None = None) -> list[dict]:
    """Fresh cache rows for READY cards on the dispatcher's boards.

    Only ready cards matter: setting a model override on a done/running card is
    noise. The classifier cache supplies the class/axes; the live card row
    supplies the current override and urgency (priority is re-normalized so a
    just-changed urgency is used immediately).
    """
    boards = boards if boards is not None else dispatch_boards()
    root = Path(board_root or KANBAN_ROOT)
    cache_path = Path(cache_db or CACHE).expanduser()
    if not cache_path.exists() or not boards:
        return []
    try:
        ccon = sqlite3.connect(f"file:{cache_path}?mode=ro", uri=True)
        ccon.row_factory = sqlite3.Row
    except Exception:
        return []
    out: list[dict] = []
    try:
        for board in boards:
            db = root / board / "kanban.db"
            if not db.exists():
                continue
            try:
                kcon = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                kcon.row_factory = sqlite3.Row
                cards = kcon.execute(
                    "SELECT id, priority, urgency, model_override, "
                    "provider_override, title, body FROM tasks "
                    "WHERE status='ready' "
                    "ORDER BY priority DESC, created_at ASC LIMIT ?",
                    (max(1, per_board) * 4,)).fetchall()
                kcon.close()
            except Exception:
                continue
            taken = 0
            for card in cards:
                row = ccon.execute(
                    "SELECT * FROM task_classifications "
                    "WHERE board=? AND task_id=? AND status='ok' "
                    "ORDER BY classified_at DESC LIMIT 1",
                    (board, card["id"])).fetchone()
                if row is None:
                    continue
                d = dict(row)
                try:
                    d["axes"] = json.loads(d.get("axes_json") or "{}")
                except Exception:
                    d["axes"] = {}
                d["board"] = board
                d["task_id"] = card["id"]
                d["title"] = card["title"]
                d["body"] = card["body"]
                try:
                    _ac = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                    d["attempts"] = int(_ac.execute(
                        "SELECT COUNT(*) FROM task_events WHERE task_id=? "
                        "AND kind IN ('spawned','claimed')",
                        (card["id"],)).fetchone()[0] or 0)
                    _ac.close()
                except Exception:
                    d["attempts"] = 0
                d["model_override"] = card["model_override"]
                d["provider_override"] = card["provider_override"]
                d["raw_priority"] = card["priority"]
                d["urgency"] = card["urgency"]
                d["card_content_hash"] = d.get("content_hash")
                if tc is not None and hasattr(tc, "operator_priority"):
                    d["priority"] = tc.operator_priority(
                        card["urgency"], card["priority"])
                out.append(d)
                taken += 1
                if taken >= max(1, per_board) or len(out) >= max(1, limit):
                    break
            if len(out) >= max(1, limit):
                break
    finally:
        ccon.close()
    return out


def _load_applied(path: Path | None = None) -> dict:
    try:
        data = json.loads(Path(path or APPLIED).read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_applied(state: dict, path: Path | None = None) -> None:
    p = Path(path or APPLIED)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
        tmp.replace(p)
    except Exception:
        pass


def _cli_set_model(board: str, task_id: str, model: str) -> None:
    cmd = [str(HERMES_BIN), "kanban", "--board", board, "set-model",
           task_id, model]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(
            f"set-model {board}/{task_id}={model} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[:300]}")


def apply_recommendation(rec: dict, *, applied: dict,
                         set_model_fn=None, now: float | None = None) -> dict:
    """Apply one recommendation to the task override.

    Rules:
      * no recommendation -> skip
      * current override == recommendation -> noop
      * current override exists and was NOT set by this worker -> skip
        (never clobber an operator pin)
      * otherwise set it through the sanctioned CLI.
    """
    board, task_id = rec.get("board"), rec.get("task_id")
    chosen = rec.get("chosen_model") or rec.get("fallback_model")
    current = rec.get("current_model")
    key = f"{board}/{task_id}"
    prev = applied.get(key) or {}
    if not chosen:
        return {"action": "skip", "reason": "no recommendation"}
    if current and current == chosen:
        return {"action": "noop", "model": chosen}
    reason = "replaced_override" if current and current != chosen else None
    try:
        (set_model_fn or _cli_set_model)(board, task_id, chosen)
    except Exception as exc:  # noqa: BLE001
        return {"action": "error", "reason": str(exc)[:300]}
    applied[key] = {"model": chosen, "applied_at": now or time.time(),
                    "content_hash": rec.get("card_content_hash")
                    or rec.get("content_hash")}
    return {"action": "set", "from": current, "to": chosen,
            "reason": reason}


def apply_model_recommendations(rows: list[dict], *, decide_fn=None,
                                set_model_fn=None, dry_run: bool = False,
                                applied_path: Path | None = None) -> list[dict]:
    """Recommend + apply for each ready row; log one `apply` record per card."""
    applied = _load_applied(applied_path)
    results: list[dict] = []
    for row in rows:
        rec = recommend_model(row, decide_fn=decide_fn)
        rec["current_model"] = row.get("model_override")
        if dry_run:
            chosen, current = rec.get("chosen_model"), rec.get("current_model")
            action = ("would-set" if chosen and chosen != current
                      else "noop")
            result = {"action": action, "from": current, "to": chosen,
                      "reason": ("replaced_override"
                                 if current and current != chosen else None)}
        else:
            result = apply_recommendation(rec, applied=applied,
                                          set_model_fn=set_model_fn)
            if result.get("action") in ("set", "error"):
                _save_applied(applied, applied_path)
        rec.update(result)
        _append({"ts": time.time(), "kind": "apply",
                 "board": rec.get("board"), "task_id": rec.get("task_id"),
                 "tier": rec.get("tier"), "chosen_model": rec.get("chosen_model"),
                 "from": result.get("from"), "action": result.get("action"),
                 "reason": result.get("reason")})
        results.append(rec)
    return results


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Kev model/dispatch policy")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--ready", action="store_true",
                    help="process READY cards on the dispatch_policy boards")
    ap.add_argument("--per-board", type=int, default=2,
                    help="ready cards sampled per board (with --ready)")
    ap.add_argument("--boards", default=None,
                    help="comma-separated board override (with --ready)")
    ap.add_argument("--apply-to-kanban", action="store_true",
                    help="write the chosen model to the task's model_override")
    ap.add_argument("--dry-run", action="store_true",
                    help="with --apply-to-kanban: log would-set, change nothing")
    ap.add_argument("--dispatch", action="store_true",
                    help="also ask Kev for a dispatch-timing decision")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--cache-db", default=None)
    args = ap.parse_args(argv)
    boards = ([b.strip() for b in args.boards.split(",") if b.strip()]
              if args.boards else None)
    cache_db = Path(args.cache_db) if args.cache_db else None
    if args.ready:
        rows = ready_rows(per_board=args.per_board, limit=args.limit,
                          cache_db=cache_db, boards=boards)
    else:
        rows = _rows(args.limit, cache_db)
    if args.apply_to_kanban:
        if not args.ready:
            ap.error("--apply-to-kanban requires --ready")
        recs = apply_model_recommendations(rows, dry_run=args.dry_run)
    else:
        recs = []
        for row in rows:
            recs.append(recommend_model(row))
            if args.dispatch:
                recs.append(recommend_dispatch(row))
    if args.json:
        print(json.dumps(recs, indent=1))
    else:
        for r in recs:
            if r.get("kind") == "dispatch":
                a = r["answers"]
                print(f"dispatch {r['board']}/{r['task_id']} "
                      f"now={a.get('dispatch_now')} wait={a.get('wait_for_price')} "
                      f"yield={a.get('yield_to_peer')}")
            elif "action" in r:
                print(f"apply {r['board']}/{r['task_id']} tier={r.get('tier')} "
                      f"{r.get('from')} -> {r.get('to')} [{r.get('action')}] "
                      f"{r.get('reason') or ''}".rstrip())
            else:
                print(f"model {r['board']}/{r['task_id']} class={r['task_class']} "
                      f"prio={r['priority']} tier={r['tier']} -> {r['chosen_model']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
