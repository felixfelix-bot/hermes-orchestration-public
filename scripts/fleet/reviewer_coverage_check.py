#!/usr/bin/env python3
"""reviewer_coverage_check.py — every review family must have >=2 lanes (G6).

The "Qwen+GLM never ran" incident happened because a family had a single lane
(ollama) and it went dry. This check asserts, for each `tier/review-<family>`:
  * >= MIN_CANDIDATES candidate models meet the tier's benchmark floor;
  * those candidates span >= MIN_PROVIDERS distinct providers (best-effort, via
    flat_router.PROVIDER_MODELS when importable).

2026-10-15 additions (the "every lane serves deepseek" incident: lanes existed
but were NOT deliverable):
  * ORPHAN check — a model the pool/tier names but no lane declares;
  * DELIVERABLE-AT-CEILING check — a candidate must have quota/price headroom at
    the review urgency ceiling (registered != deliverable).

Report-only + operator alert. Exit 0 always.
Usage: reviewer_coverage_check.py [--json] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
MIN_CANDIDATES = int(os.environ.get("REVIEWER_MIN_CANDIDATES", "2"))
MIN_PROVIDERS = int(os.environ.get("REVIEWER_MIN_PROVIDERS", "2"))

_CODING = {"economy": 0, "solid": 1, "pro": 2}
_TOOL = {"ok": 0, "good": 1, "strong": 2}


def _yaml(name: str) -> dict:
    try:
        import yaml
        return yaml.safe_load((BOT / name).read_text()) or {}
    except Exception:
        return {}


def _meets_floor(rec: dict, tier: dict) -> bool:
    cc = _CODING.get(str(rec.get("coding_class", "economy")).lower(), 0)
    tu = _TOOL.get(str(rec.get("tool_use", "ok")).lower(), 0)
    ctx = int(rec.get("context_window", 0) or 0)
    return (cc >= _CODING.get(str(tier.get("min_coding_class", "solid")).lower(), 1)
            and tu >= _TOOL.get(str(tier.get("min_tool_use", "good")).lower(), 1)
            and ctx >= int(tier.get("min_context", 0) or 0))


def _provider_family(lane: str) -> str:
    """Collapse lane suffixes so ollama_cloud_2/_3 count as ONE provider family."""
    import re
    return re.sub(r"_\d+$", "", str(lane or ""))


def _provider_map() -> dict:
    """model -> set(provider FAMILIES), from flat_router.PROVIDER_MODELS."""
    import contextlib
    import io
    try:
        sys.path.insert(0, str(BOT))
        with contextlib.redirect_stdout(io.StringIO()):
            import flat_router as fr  # type: ignore
        out: dict = {}
        for lane, models in (getattr(fr, "PROVIDER_MODELS", {}) or {}).items():
            fam = _provider_family(lane)
            for m in models:
                out.setdefault(m, set()).add(fam)
        return out
    except Exception:
        return {}


def _canon(model: str) -> str:
    """Canonicalize via flat_router (best-effort; identity when unavailable)."""
    try:
        sys.path.insert(0, str(BOT))
        import flat_router as fr  # type: ignore
        return fr.canonicalize_model(model) or model
    except Exception:
        return model


def _registered(pmap: dict) -> set:
    """Canonical ids registered on >=1 lane (pmap keys + their canonical forms)."""
    reg = set(pmap)
    reg |= {_canon(m) for m in pmap}
    return reg


def _review_family_models() -> dict:
    """reviewer profile -> model from review_family_priority.json (best-effort)."""
    try:
        doc = json.loads((BOT / "review_family_priority.json").read_text())
    except Exception:
        return {}
    out = {}
    for row in doc.get("profiles") or []:
        prof, model = row.get("profile"), row.get("model")
        if prof and model:
            out[prof] = model
    return out


def orphan_models(pmap: dict | None = None) -> list[dict]:
    """Reviewer-referenced models that NO lane declares.

    A model the review pool or a ``tier/review-*`` names but no lane serves can
    never answer: the review fails closed (good) or, without the
    X-No-Class-Fallback opt-in, is silently substituted to another family
    (bad). Orphans are structural and never self-heal, so surface them.
    """
    pmap = pmap if pmap is not None else _provider_map()
    if not pmap:
        return []  # router not importable -> cannot evaluate (never false-positive)
    reg = _registered(pmap)
    out: list[dict] = []
    for prof, model in _review_family_models().items():
        if _canon(model) not in reg and model not in reg:
            out.append({"model": model, "source": f"pool:{prof}"})
    tiers = (_yaml("model_tiers.yaml").get("tiers") or {})
    for tname, t in tiers.items():
        if not str(tname).startswith("tier/review-"):
            continue
        for cand in (t.get("candidates") or []):
            if _canon(cand) not in reg and cand not in reg:
                out.append({"model": cand, "source": tname})
    return out


def _review_ceiling() -> float:
    """$/M ceiling for the review urgency (`now` -> `urgent` bucket). Default 0.70."""
    try:
        import yaml
        doc = yaml.safe_load((BOT / "dispatch_budget.yaml").read_text()) or {}
        return float((doc.get("ceiling_per_m") or {}).get("urgent", 0.70))
    except Exception:
        return 0.70


def _deliverable(model: str, ceiling: float):
    """True if a lane serves *model* at <= ceiling; None when not evaluable.

    Registered-on-a-lane is not the same as deliverable: the lane must have
    quota/price headroom at the review ceiling (a 100%-used z.ai window prices to
    +inf and is skipped). Returns None (never a false alarm) when the router
    registry is unavailable.
    """
    try:
        sys.path.insert(0, str(BOT))
        import flat_router as fr  # type: ignore
        cands = fr.select_provider(model, caller_class="internal")
    except Exception:
        return None
    for c in cands or []:
        try:
            cost = float(getattr(c, "effective_cost", float("inf")))
        except Exception:
            continue
        if math.isfinite(cost) and cost <= ceiling:
            return True
    return False


def deliverable_families(ceiling: float | None = None) -> list[dict]:
    """Per review tier: is any candidate DELIVERABLE at the review ceiling?

    The 2026-10-15 "every lane serves deepseek" incident: the lanes were
    REGISTERED but not DELIVERABLE (z.ai 100% used, ollama weekly 100%, GLM's
    cheapest lane $0.5782/M above the `soon` $0.50 ceiling). This reports the
    availability that actually matters, not registry breadth.
    """
    ceiling = _review_ceiling() if ceiling is None else ceiling
    tiers = (_yaml("model_tiers.yaml").get("tiers") or {})
    out = []
    for tname, t in tiers.items():
        if not str(tname).startswith("tier/review-"):
            continue
        cands = [c for c in (t.get("candidates") or []) if c]
        states = [_deliverable(c, ceiling) for c in cands]
        if any(s is True for s in states):
            state: bool | None = True
        elif any(s is None for s in states):
            state = None
        else:
            state = False
        out.append({"tier": tname, "ceiling_per_m": ceiling,
                    "candidates": cands, "deliverable": state})
    return out


def coverage() -> list[dict]:
    bench = (_yaml("model_benchmarks.yaml").get("models") or {})
    tiers = (_yaml("model_tiers.yaml").get("tiers") or {})
    pmap = _provider_map()
    out = []
    for tname, t in tiers.items():
        if not str(tname).startswith("tier/review-"):
            continue
        quals, provs = [], set()
        for cand in (t.get("candidates") or []):
            rec = bench.get(cand)
            if rec is None:
                for _m, r in bench.items():
                    if cand in (r.get("reported_as") or []):
                        rec = r
                        break
            if rec and _meets_floor(rec, t):
                quals.append(cand)
                provs |= pmap.get(cand, set())
        ok = (len(quals) >= MIN_CANDIDATES
              and (not pmap or len(provs) >= MIN_PROVIDERS))
        out.append({"tier": tname, "qualified": quals,
                    "providers": sorted(provs), "ok": ok})
    return out


def _alert(text: str) -> str:
    try:
        sys.path.insert(0, str(HERMES / "scripts"))
        from operator_alert import post_alert  # type: ignore
        return post_alert(text, topic="reviewer-coverage", cooldown_s=86400)
    except Exception:
        return "unconfigured"


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    rows = coverage()
    bad = [r for r in rows if not r["ok"]]
    orphans = orphan_models()
    deliv = deliverable_families()
    starved_deliv = [d for d in deliv if d["deliverable"] is False]
    if args.json:
        print(json.dumps({"families": rows, "starved": bad, "orphans": orphans,
                          "deliverable": deliv}, indent=1))
    else:
        print(f"reviewer-coverage-check: {len(rows)} review tier(s), "
              f"{len(bad)} starved, {len(orphans)} orphaned model(s), "
              f"{len(starved_deliv)} undeliverable at ceiling")
        for r in rows:
            print(f"  {'OK ' if r['ok'] else 'BAD'} {r['tier']}: "
                  f"{len(r['qualified'])} floor-qualified, providers={r['providers']}")
        for o in orphans:
            print(f"  ORPHAN {o['model']} ({o['source']}): no lane declares it")
        for d in deliv:
            if d["deliverable"] is not True:
                print(f"  {'UNKNOWN' if d['deliverable'] is None else 'BLOCKED'} "
                      f"{d['tier']}: no candidate deliverable at "
                      f"${d['ceiling_per_m']}/M (candidates={d['candidates']})")
    if (bad or orphans or starved_deliv) and not args.dry_run:
        lines = [f"- {r['tier']}: {len(r['qualified'])} floor-qualified, "
                 f"providers={r['providers']}" for r in bad]
        lines += [f"- ORPHAN {o['model']} ({o['source']}): no lane declares it "
                  f"— the review fails closed or is substituted" for o in orphans]
        lines += [f"- {d['tier']}: NO lane deliverable at ${d['ceiling_per_m']}/M "
                  f"(candidates={d['candidates']}) — cross-family review blocked"
                  for d in starved_deliv]
        _alert("⚠️ reviewer family coverage:\n" + "\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
