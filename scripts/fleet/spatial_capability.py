#!/usr/bin/env python3
"""spatial_capability.py — production-side spatial-capability floor.

Pure logic (no I/O except the two config reads). Given a card's author lane
(a profile's ``model.default`` — a concrete id or a ``tier/*`` alias), decide
whether that lane can satisfy a spatial/visual capability floor. Used by the
gate_engine ``spatial_capability`` gate (shadow-first).

Design:
  * Axis vocabulary and ordering come from ``scripts/engine/src/task_capabilities.py``
    (the peer-reviewed taxonomy), NOT a second copy.
  * A ``tier/*`` reference is satisfied if ANY of its candidates meets the floor
    (the router may serve any candidate). A concrete id is checked directly.
  * An UNDECLARED axis is its lowest level (fail-closed): an unknown capability
    never satisfies a floor. A config with NO capability declared therefore
    fails a spatial floor — exactly the 2026-10-17 defect.
  * Mode precedence: config ``mode`` > kill-switch file > default ``shadow``.

The module is deliberately model-literal-free: it reads capabilities from
``state/fleet/model_benchmarks.yaml`` via ``model_registry``.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _c in (_HERE, _HERE.parent / "engine" / "src"):
    if str(_c) not in sys.path:
        sys.path.insert(0, str(_c))

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None

try:
    import task_capabilities as tc  # scripts/engine/src/task_capabilities.py
except Exception:  # pragma: no cover
    tc = None

try:
    import model_registry  # scripts/fleet/model_registry.py
except Exception:  # pragma: no cover
    model_registry = None

DEFAULT_POLICY = "state/fleet/capability_routing.yaml"
DEFAULT_KILL_SWITCH = "~/.hermes/bot/.disable_spatial_routing"


def load_policy(path: str | Path | None = None) -> dict:
    """The capability-routing policy, or {} when unreadable (gate then N/A).

    Resolution order: an explicit path, then a repo-relative
    ``state/fleet/capability_routing.yaml`` (in-repo/worktree), then the
    deployed ``~/.hermes/bot/capability_routing.yaml`` (node layout, beside
    gates.json / model_benchmarks.yaml).
    """
    if yaml is None:
        return {}
    cands: list[Path] = []
    if path:
        cands.append(Path(path))
    else:
        here = Path(__file__).resolve()
        for base in (here.parent, *here.parents[:6]):
            cands.append(base / DEFAULT_POLICY)
        cands.append(Path.home() / ".hermes" / "bot" / "capability_routing.yaml")
    for c in cands:
        try:
            data = yaml.safe_load(Path(c).read_text())
            if isinstance(data, dict) and data:
                return data
        except Exception:
            continue
    return {}


def mode(policy: dict, kill_switch: str | Path | None = None,
         *, exists: bool | None = None) -> str:
    """Effective mode. The kill switch is a HARD OVERRIDE to shadow.

    Precedence: kill-switch file present -> `shadow` (a safety override that
    wins even over `mode: enforce`); otherwise the config `mode`; otherwise
    `shadow`. The kill switch is considered present if the configured path OR
    the default path (``~/.hermes/bot/.disable_spatial_routing``) exists, so a
    custom `kill_switch_file` cannot accidentally ignore the standard one.

    `exists` overrides the filesystem check (for tests).
    """
    if exists is True:
        return "shadow"
    if exists is None:
        paths = []
        for p in (kill_switch, policy.get("kill_switch_file"), DEFAULT_KILL_SWITCH):
            if p:
                paths.append(Path(os.path.expanduser(str(p))))
        if any(p.exists() for p in paths):
            return "shadow"
    m = str(policy.get("mode") or "shadow").strip().lower()
    return "enforce" if m == "enforce" else "shadow"


def scoped_boards(policy: dict) -> set[str]:
    return {str(b).strip().lower() for b in (policy.get("scoped_boards") or [])}


def required_axes(policy: dict, class_name: str) -> dict:
    """The axis floor for a class, or {} when the class is missing/malformed.

    Guarded against a malformed `classes` entry (a non-dict value) so a config
    typo can never raise out of the gate (cold review Q3).
    """
    classes = policy.get("classes")
    cls = classes.get(class_name) if isinstance(classes, dict) else None
    axes = cls.get("axes") if isinstance(cls, dict) else None
    if not isinstance(axes, dict):
        return {}
    return {str(k): str(v) for k, v in axes.items()}


def class_for_triggered_card(policy: dict, *, triggered: bool,
                             opted_out: bool) -> str:
    """The class a card is held to.

    A card that DECLARES a spatial trigger is `spatial_required`, regardless of
    an `spatial_tag: none` opt-out — a contradictory declaration fails CLOSED
    (the trigger wins; cold review R8). A policy that (mis)sets
    `default_class_when_triggered` to an empty/non-spatial value is also coerced
    to `spatial_required` — a triggered card must never be made `non_spatial`
    (cold review R9). A non-triggered card (opt-out or nothing) is `non_spatial`
    (no floor).
    """
    if not triggered:
        return "non_spatial"
    cls = str(policy.get("default_class_when_triggered") or "spatial_required")
    return cls if cls not in ("", "non_spatial") else "spatial_required"


def meets(axes: dict, capability: dict) -> bool:
    """True when `capability` (axis->level) satisfies every floor in `axes`.

    Undeclared axis == lowest level (fail-closed). Uses task_capabilities'
    ordering when available; otherwise an exact-match fallback.
    """
    if not axes:
        return True
    for axis, minimum in axes.items():
        declared = (capability or {}).get(axis)
        if tc is not None:
            if declared is None:
                declared = tc.LEVELS.get(axis, ("none",))[0]
            if not tc.level_at_least(axis, declared, minimum):
                return False
        else:  # pragma: no cover - task_capabilities is a repo dependency
            if declared != minimum:
                return False
    return True


def _axes_of(model: str, bench: dict) -> dict:
    rec = bench.get(model) or {}
    axes = {}
    for a in ("vision", "spatial", "chart", "schematic"):
        v = rec.get(a)
        if isinstance(v, str):
            axes[a] = v
    return axes


def lane_candidates(ref: str, tiers: dict) -> list[str]:
    """The concrete model ids a lane reference could resolve to.

    A `tier/<name>` reference exposes its candidate pool (the router may serve
    any); a concrete id is a single candidate. An empty/unknown ref is [].
    """
    ref = (ref or "").strip()
    if not ref:
        return []
    if ref.startswith("tier/"):
        cands = (tiers.get(ref) or {}).get("candidates") or []
        return [str(m) for m in cands]
    return [ref]


def capability_ok(ref: str, axes: dict, *, bench: dict, tiers: dict) -> bool:
    """True when SOME single lane candidate meets ALL floor axes.

    A tier is satisfied only if ONE candidate meets every axis — NOT the
    per-axis union of candidates (a union could pass while no serveable model
    actually does; cold review Q1). A concrete ref is checked directly.
    """
    cands = lane_candidates(ref, tiers)
    if not cands:
        return meets(axes, {}) if not axes else False
    return any(meets(axes, _axes_of(m, bench)) for m in cands)


def _yaml_at(paths: list[Path], key: str) -> dict:
    """First candidate whose YAML parses to a dict with a NON-EMPTY `key` sub-dict.

    Requires the expected key to be present and non-empty so a stale/empty or
    wrong-layout file does not mask a valid one further down the list (cold
    review). Malformed/unreadable files are skipped, never raised.
    """
    if yaml is None:
        return {}
    for p in paths:
        try:
            d = yaml.safe_load(Path(p).read_text())
        except Exception:
            continue
        if isinstance(d, dict) and isinstance(d.get(key), dict) and d[key]:
            return d
    return {}


def load_bench_and_tiers() -> tuple[dict, dict]:
    """(benchmarks.models, tiers) resolved from node (bot_dir) OR repo layout.

    The node keeps these at ``~/.hermes/bot/`` (model_registry assumes a repo
    layout and returns {} on a node, making every spatial lane look incapable).
    Resolve bot_dir first, then the repo layout, accepting the first file that
    actually carries the expected key (so an empty/stale file cannot mask a
    valid one).
    """
    here = Path(__file__).resolve()
    repo_bases = [b for b in (here.parent, *here.parents[:6])]
    repo_bench = [b / "state" / "fleet" / "model_benchmarks.yaml" for b in repo_bases]
    repo_tiers = [b / "state" / "fleet" / "model_tiers.yaml" for b in repo_bases]
    bot = Path.home() / ".hermes" / "bot"
    bench_doc = _yaml_at([bot / "model_benchmarks.yaml", *repo_bench], "models")
    tiers_doc = _yaml_at([bot / "model_tiers.yaml", *repo_tiers], "tiers")
    bench = bench_doc.get("models") if isinstance(bench_doc.get("models"), dict) else {}
    tiers = tiers_doc.get("tiers") if isinstance(tiers_doc.get("tiers"), dict) else {}
    return bench, tiers

