#!/usr/bin/env python3
"""apply_worker_tiers.py — converge worker profiles' ``model.default`` to the
tier aliases declared in a map file (config-as-code; replaces hand-edits).

The map (``worker_tier_map.json``) declares a default alias, per-profile
overrides, and excluded globs (e.g. pinned reviewers). This makes the tier flip
reproducible and adds a ``--check`` drift assertion so a later playbook run
(e.g. role 25 pinning a concrete model) can never silently revert it.

Usage:
  apply_worker_tiers.py --map worker_tier_map.json [--apply|--check] [--json]
Exit: 0 ok; 1 drift in --check mode.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path


def set_model_default(text: str, value: str) -> tuple[str, bool]:
    """Set the ``model.default`` in a Hermes profile config.yaml.

    Only the ``default:`` line inside the top-level ``model:`` block is touched.
    Returns (new_text, changed).

    A config with NO ``model:`` block (or no ``default:`` in it) is left
    UNCHANGED and returns ``(text, False)`` — it is not an error. Raising here
    (2026-10-17) aborted the whole role-25 converge loop on the first profile
    without a model block (`worker-base`/`worker-nid`/`worker-routing`), so no
    worker was converged and the drift assertion then failed with 26 drifted.
    Such a profile inherits its model; inserting a block would be a policy
    decision this tool must not make silently.
    """
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if re.match(r"^model:\s*(#.*)?$", line):
            for j in range(i + 1, len(lines)):
                if re.match(r"^\S", lines[j]) and lines[j].strip():
                    break  # left the model block
                m = re.match(r"^(\s+)default:\s*(.*?)(\s*#.*)?$", lines[j])
                if m:
                    if m.group(2).strip() == value:
                        return text, False
                    lines[j] = f"{m.group(1)}default: {value}\n"
                    return "".join(lines), True
            break
    return text, False


def _read_model_default(text: str) -> str | None:
    """The value of ``model.default`` in a Hermes profile config.yaml.

    Uses the YAML parser (PyYAML) rather than a hand-rolled regex. A hand-rolled
    reader produced a stream of cold-review findings (R1-R7): it read the wrong
    ``default:`` (agent.default / a nested model key), mishandled 4-space and tab
    indentation, inline flow maps, quoted keys (``"default":``), and double-quoted
    YAML escapes. The parser handles all of these correctly.

    Returns:
      * the ``str`` value of ``model.default`` when present;
      * the RAW text of the top-level ``model`` value when it is present but NOT
        a mapping (e.g. an inline scalar/flow map) — a non-``tier/`` string, so
        the profile fails CLOSED as drift rather than being reported clean;
      * ``None`` when there is no ``model`` key, or it is a mapping with no
        ``default`` (the profile inherits its model);
      * a fail-closed sentinel ``"<unparsed-config>"`` when the YAML is invalid
        (a non-tier string -> drift), never None (which would hide a pin).
    """
    try:
        import yaml
    except Exception:  # pragma: no cover - PyYAML is a fleet dependency
        yaml = None
    if yaml is not None:
        try:
            doc = yaml.safe_load(text)
        except Exception:
            return "<unparsed-config>"
        if not isinstance(doc, dict) or "model" not in doc:
            return None
        model = doc["model"]
        if not isinstance(model, dict):
            return str(model) if model is not None else None
        if "default" not in model:
            return None
        val = model.get("default")
        return None if val is None else str(val)
    # Fallback (no PyYAML): block-scan top-level model:'s direct child default.
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        m0 = re.match(r"^model:\s*(.*)$", line)
        if not m0:
            continue
        if m0.group(1).strip() and not m0.group(1).strip().startswith("#"):
            return m0.group(1).strip()
        child_indent: int | None = None
        for line2 in lines[idx + 1:]:
            if not line2.strip() or line2.strip().startswith("#"):
                continue
            ind = len(line2) - len(line2.lstrip(" \t"))
            if ind <= 0:
                break
            if child_indent is None:
                child_indent = ind
            if ind != child_indent:
                continue
            m = re.match(r"^['\"]?default['\"]?:\s*(.*)$", line2.strip())
            if m:
                return m.group(1).split(" #")[0].strip().strip("'\"") or None
        return None
    return None


def target_for(name: str, mapping: dict) -> str | None:
    """Resolve the target alias for a profile, or None if excluded."""
    for pat in mapping.get("exclude_globs", []):
        if fnmatch.fnmatch(name, pat):
            return None
    return mapping.get("overrides", {}).get(name, mapping.get("default"))


def plan(mapping: dict, profiles_dir: Path) -> list[tuple[str, str, str]]:
    """Return [(profile, current, target)] for managed profiles.

    Managed = every ``worker-*`` profile PLUS any profile named in the map's
    ``overrides`` (e.g. ``astra-consultant``, which is NOT a ``worker-*`` name but
    IS a spatial profile the guard must see — cold review R7). ``exclude_globs``
    (e.g. ``worker-reviewer-*``) still wins.
    """
    overrides = mapping.get("overrides", {}) or {}
    names: set[str] = set()
    for cfg in profiles_dir.glob("worker-*/config.yaml"):
        names.add(cfg.parent.name)
    for name in overrides:
        if (profiles_dir / name / "config.yaml").is_file():
            names.add(name)
    out = []
    for name in sorted(names):
        target = target_for(name, mapping)
        if target is None:
            continue
        cur = _read_model_default((profiles_dir / name / "config.yaml").read_text())
        out.append((name, cur if cur else "?", target))
    return out


#: Tier aliases whose work is spatial/visual. A worker whose map target is one
#: of these MUST NOT be pinned to a concrete model — a concrete pin is almost
#: always a non-spatial lane (the 2026-10-17 drift: every spatial worker was
#: pinned to a concrete non-spatial model by restore-worker-model-config.sh).
SPATIAL_TIERS = {
    "tier/spatial-worker",
    "tier/vision-plot",
    "tier/schematic-review",
    "tier/visual-consultant",
    "tier/review-spatial",
}

#: Profiles whose WORK is spatial/visual regardless of what the map currently
#: says. This is the second, independent signal a profile is spatial: without it
#: a map that (mis)declares a spatial worker's target as a CONCRETE model would
#: hide the drift — `spatial_drift()` keyed only on the target would see a
#: non-spatial target and skip the row (cold review R1, 2026-10-17).
#:
#: NOTE: `astra-consultant` is deliberately NOT here. It is a CONSULTANT managed
#: by role 14, and its concrete spatial-model pin is REQUIRED by doctrine
#: (`visual-consultant/SKILL.md`: a tier alias silently resolved to a
#: non-spatial lane). A concrete pin of a spatial model on the consultant is
#: correct; this guard targets factory `worker-*` profiles pinned off their
#: spatial tier (cold review R7).
SPATIAL_WORKERS = {
    "worker-pcb",
    "worker-art",
    "worker-layout",
    "worker-proteomics",
}


def _is_spatial_worker(name: str, target: str) -> bool:
    """True when a profile is a spatial worker by EITHER signal.

    Name (the work is spatial) or map target (a spatial tier). Both are needed:
    the name catches a map target mis-declared as a concrete model, the target
    catches a spatial-tier worker the name set does not yet list.
    """
    return name in SPATIAL_WORKERS or target in SPATIAL_TIERS


def spatial_drift(rows: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """Rows where a spatial worker resolves to a concrete (non-tier) model.

    `rows` are (profile, current, target) from :func:`plan`. A spatial worker is
    one identified by profile NAME (:data:`SPATIAL_WORKERS`) or by map TARGET
    (:data:`SPATIAL_TIERS`).

    It is DRIFT when EITHER the live `current` value OR the map `target` is a
    concrete model id (not a `tier/` alias):

    * `current` concrete — the live profile is pinned off-tier (the 2026-10-17
      incident: `restore-worker-model-config.sh` wrote a concrete non-spatial
      model).
    * `target` concrete — the MAP itself would converge the worker onto a
      concrete non-spatial lane (cold review R1); role 25's `--apply` would
      write it.

    A spatial worker is NOT flagged when both `current` and `target` are
    `tier/*` aliases — even a non-spatial one like `tier/worker-heavy`
    (review R2): alias-vs-alias mismatch is the map `--check`'s business, and
    the router resolves the alias. The ONLY thing this guard forbids is a
    concrete (non-tier) model on a spatial worker.
    """
    drift = []
    for name, current, target in rows:
        if not _is_spatial_worker(name, target):
            continue
        for model in (current, target):
            if model and model != "?" and not model.startswith("tier/"):
                drift.append((name, current, target))
                break
    return drift


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--map", required=True)
    ap.add_argument("--profiles-dir", default=str(Path.home() / ".hermes/profiles"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--check-spatial", action="store_true",
                    help="fail if any spatial worker is pinned to a concrete "
                         "(non-tier) model — the 2026-10-17 drift class")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    mapping = json.loads(Path(args.map).read_text())
    profiles_dir = Path(args.profiles_dir).expanduser()
    rows = plan(mapping, profiles_dir)
    # A spatial worker must NOT be excluded from management by an exclude_glob
    # (e.g. exclude_globs:["worker-pcb"]) — that silently disarms the guard while
    # both checks report clean (cold review R8). Report it and fail --check-spatial.
    excluded_spatial = [n for n in sorted(SPATIAL_WORKERS)
                        if target_for(n, mapping) is None
                        and (profiles_dir / n / "config.yaml").is_file()]
    # A profile with NO `model:` block inherits its model and is NOT
    # convergent drift — reporting it as drift made role 25's --check fail on
    # every node (worker-base/worker-nid/worker-routing). Track it separately.
    modelless = [n for n, c, _t in rows if c == "?"]
    drift = [(n, c, t) for n, c, t in rows if c != "?" and c != t]
    sdrift = spatial_drift(rows)

    changed = []
    if args.apply:
        for name, cur, target in drift:
            cfg = profiles_dir / name / "config.yaml"
            new, ch = set_model_default(cfg.read_text(), target)
            if ch:
                cfg.write_text(new)
                changed.append(name)

    if args.json:
        print(json.dumps({"managed": len(rows), "drift": drift,
                          "modelless": modelless,
                          "excluded_spatial": excluded_spatial,
                          "spatial_drift": sdrift, "changed": changed}))
    else:
        print(f"worker tiers: {len(rows)} managed, {len(drift)} drifted"
              + (f", {len(changed)} applied" if args.apply else "")
              + (f", {len(modelless)} modelless(inherit)" if modelless else ""))
        for n, c, t in drift:
            print(f"  {n}: {c} -> {t}")
        if excluded_spatial:
            print(f"spatial workers EXCLUDED from management (config error): "
                  f"{excluded_spatial}")
        if sdrift:
            print(f"spatial workers pinned to a concrete (non-tier) model: "
                  f"{len(sdrift)}")
            for n, c, t in sdrift:
                print(f"  SPATIAL-DRIFT {n}: {c} -> expected {t}")

    if args.check and drift:
        return 1
    if args.check_spatial and (sdrift or excluded_spatial):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
