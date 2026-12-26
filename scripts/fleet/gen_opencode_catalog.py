#!/usr/bin/env python3
"""Generate the opencode `provider.zaiproxy.models` map from the router registry.

The flat router is the source of truth for which model ids it can resolve. For a
custom OpenAI-compatible provider opencode needs an explicit `models` map, so we
pin the CANONICAL set the router serves and attach each model's context window
(from ``model_context_registry.json``) so opencode's auto-compaction trigger is
correct (it uses ``limit.context - maxOutputTokens``; a missing limit disables or
mis-sizes compaction).

Canonical-only (2026-10-15, operator directive): the picker previously unioned
``flat_router.MODEL_ALIASES``, which surfaced every legacy spelling as its own
"endpoint" (e.g. 15 DeepSeek near-duplicates). Aliases still RESOLVE at the
router (``canonicalize_model``), so exposing them in the picker is redundant —
the router decides the lane. Only canonical ids are listed; the tier routing
aliases (``EXTRA_ALIASES``) are kept because they are real routing entry points.

NOTE: ``deepseek/deepseek-flash`` is the fleet's canonical for DeepSeek **V4.1**
Flash, NOT the older V4 — every legacy/V4 spelling aliases to it and the router
dispatches it to the V4.1 endpoint ids (see ``flat_router.MODEL_ALIASES`` and
``zai_proxy._PROVIDER_MODEL_NAMES``). The short name is not a downgrade.

Excluded: internal routing aids that are not user-selectable models
(``hermes/workhorse`` general alias, ``codex-auto-review``, ``gpt-reserve``).

Usage:
    python3 scripts/fleet/gen_opencode_catalog.py                 # models map (JSON)
    python3 scripts/fleet/gen_opencode_catalog.py --ids           # id list
    python3 scripts/fleet/gen_opencode_catalog.py --check <file>  # assert coverage + limits
    python3 scripts/fleet/gen_opencode_catalog.py --write <file>  # rewrite in place
    python3 scripts/fleet/gen_opencode_catalog.py --write-template <file>
"""
from __future__ import annotations

import contextlib
import io
import json
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve()
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO / "scripts" / "engine"))
# flat_router emits bridge/status lines on import and on first registry access;
# swallow them so stdout carries ONLY the ids/map this tool produces.
with contextlib.redirect_stdout(io.StringIO()):
    import flat_router as fr  # noqa: E402

# Internal routing aids — resolvable by the router but NOT selectable models.
INTERNAL = {"hermes/workhorse", "codex-auto-review", "gpt-reserve"}

# Extra resolvable aliases worth exposing in the picker (tier routing).
EXTRA_ALIASES = ["tier/manager-min", "tier/vision-plot", "tier/visual-consultant",
                 "tier/auto", "tier/auto-1m", "tier/economy-worker"]

# The Jinja token in the role-89 template that must survive a JSON round-trip.
_SECRET_REF = "{file:{{ router_peer_secret_file }}}"
_SENTINEL = "__OC_SECRET_REF_SENTINEL__"

# Default per-model output cap when the registry has no explicit entry. Pinning
# `output` keeps the compaction trigger (context - output) stable and prevents an
# absent value from being read as 0. A future output governor
# (`model_output_registry.json`) can override per model — see
# docs/PLAN-opencode-catalog-review-availability.md (Phase 2B, deferred).
DEFAULT_OUTPUT_TOKENS = 65536


def _registry_paths() -> list[pathlib.Path]:
    # Repo desired state is canonical; the deployed copy is only a fallback
    # (e.g. running the generator from an installed tool outside the repo).
    return [
        REPO / "config" / "desired" / "router" / "model_context_registry.json",
        pathlib.Path.home() / ".hermes" / "bot" / "model_context_registry.json",
    ]


def context_registry() -> dict:
    """model id -> context window, from the first readable registry copy."""
    for p in _registry_paths():
        try:
            if p.is_file():
                doc = json.loads(p.read_text())
                if isinstance(doc, dict):
                    return doc
        except Exception:
            continue
    return {}


def _output_registry() -> dict:
    """Optional per-model output cap overrides (Phase 2B; empty by default)."""
    for p in [pathlib.Path.home() / ".hermes" / "bot" / "model_output_registry.json",
              REPO / "config" / "desired" / "router" / "model_output_registry.json"]:
        try:
            if p.is_file():
                doc = json.loads(p.read_text())
                if isinstance(doc, dict):
                    return doc
        except Exception:
            continue
    return {}


def catalog_ids() -> list[str]:
    """Every user-selectable CANONICAL id zaiproxy can resolve, sorted.

    Legacy spellings (``MODEL_ALIASES`` keys) are intentionally NOT listed: they
    resolve to a canonical at the router, so listing them only duplicates the
    picker. See the module docstring.
    """
    with contextlib.redirect_stdout(io.StringIO()):
        ids = {m for ms in fr.PROVIDER_MODELS.values() for m in ms}
    ids -= INTERNAL
    ids |= set(EXTRA_ALIASES)
    return sorted(ids)


def _limit_for(mid: str, ctx: dict, out: dict) -> dict | None:
    context = ctx.get(mid)
    if not context:
        return None  # unknown window (e.g. a tier routing alias) -> no limit
    output = out.get(mid, DEFAULT_OUTPUT_TOKENS)
    try:
        return {"context": int(context), "output": int(output)}
    except (TypeError, ValueError):
        return {"context": int(context), "output": DEFAULT_OUTPUT_TOKENS}


def models_map() -> dict:
    ctx, out = context_registry(), _output_registry()
    result: dict[str, dict] = {}
    for mid in catalog_ids():
        entry: dict = {"name": mid}
        limit = _limit_for(mid, ctx, out)
        if limit is not None:
            entry["limit"] = limit
        result[mid] = entry
    return result


def _merged(existing: dict) -> dict:
    """models_map() but preserving an existing pretty `name` per id."""
    ctx, out = context_registry(), _output_registry()
    merged: dict[str, dict] = {}
    for mid in catalog_ids():
        old = (existing or {}).get(mid) or {}
        entry = {"name": old.get("name") or mid}
        limit = _limit_for(mid, ctx, out)
        if limit is not None:
            entry["limit"] = limit
        merged[mid] = entry
    return merged


def _models_of(doc: dict) -> dict:
    return ((doc.get("provider") or {}).get("zaiproxy") or {}).get("models") or {}


def _check(path: str) -> int:
    doc = json.loads(pathlib.Path(path).read_text())
    models = _models_of(doc)
    missing = [m for m in catalog_ids() if m not in models]
    ctx = context_registry()
    bad_limits = []
    for mid, entry in models.items():
        want = ctx.get(mid)
        if not want:
            continue
        got = (entry.get("limit") or {}).get("context")
        if got != int(want):
            bad_limits.append((mid, got, int(want)))
    if missing:
        print(f"{path}: MISSING {len(missing)} ids: {missing}", file=sys.stderr)
    if bad_limits:
        print(f"{path}: BAD limits (model, got, want): {bad_limits}", file=sys.stderr)
    if missing or bad_limits:
        return 1
    print(f"{path}: covers all {len(catalog_ids())} ids; limits match the registry")
    return 0


def _write(path: str) -> int:
    p = pathlib.Path(path)
    doc = json.loads(p.read_text())
    doc.setdefault("provider", {}).setdefault("zaiproxy", {})["models"] = \
        _merged(_models_of(doc))
    p.write_text(json.dumps(doc, indent=2) + "\n")
    print(f"{path}: wrote {len(_models_of(doc))} models")
    return 0


def _write_template(path: str) -> int:
    p = pathlib.Path(path)
    text = p.read_text().replace(_SECRET_REF, _SENTINEL)
    doc = json.loads(text)
    doc.setdefault("provider", {}).setdefault("zaiproxy", {})["models"] = \
        _merged(_models_of(doc))
    out = json.dumps(doc, indent=2) + "\n"
    p.write_text(out.replace(_SENTINEL, _SECRET_REF))
    print(f"{path}: wrote {len(_models_of(doc))} models")
    return 0


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--ids":
        print("\n".join(catalog_ids()))
        return 0
    if args and args[0] == "--check":
        return _check(args[1])
    if args and args[0] == "--write":
        return _write(args[1])
    if args and args[0] == "--write-template":
        return _write_template(args[1])
    print(json.dumps(models_map(), indent=6))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
