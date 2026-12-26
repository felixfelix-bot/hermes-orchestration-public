#!/usr/bin/env python3
"""apply_worker_caps.py — converge managed profiles' ``agent.max_turns`` to a
tiered floor (config-as-code; replaces hand-edits).

The map (``worker_caps.json``) declares:
  * ``min_max_turns``   — default floor,
  * ``tier_floors``     — floor keyed by the profile's ``model.default`` tier
                          (coding/heavy need more turns than light work),
  * ``managed_globs``   — profile dirs to manage (e.g. worker-*, manager),
  * ``overrides``       — exact per-profile values (win over the tier floor),
  * ``exclude_globs``   — profiles owned elsewhere (e.g. reviewers by role 14).

A single-shot/offload worker is bounded by ``agent.max_turns``; below the floor
it dies after verification but before commit/push/PR. This keeps the floor
reproducible and adds a ``--check`` drift assertion.

Usage:
  apply_worker_caps.py --map worker_caps.json [--apply|--check] [--json]
Exit: 0 ok; 1 drift in --check mode.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path

_AGENT = re.compile(r"^agent:\s*(#.*)?$")
_MAX_TURNS = re.compile(r"^(\s+)max_turns:\s*(.*?)(\s*#.*)?$")
_MODEL = re.compile(r"^model:\s*(#.*)?$")
_DEFAULT = re.compile(r"^\s+default:\s*(\S+)")


def set_agent_max_turns(text: str, value: int) -> tuple[str, bool]:
    """Set ``agent.max_turns`` in a Hermes profile config.yaml.

    Only the ``max_turns`` line inside the top-level ``agent:`` block is
    touched; the key (or whole block) is inserted when absent. Returns
    (new_text, changed).
    """
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        if not _AGENT.match(line):
            continue
        end = len(lines)
        for j in range(i + 1, len(lines)):
            if lines[j].strip() and not lines[j][0].isspace():
                end = j
                break
        for j in range(i + 1, end):
            m = _MAX_TURNS.match(lines[j])
            if m:
                if m.group(2).strip() == str(value):
                    return text, False
                lines[j] = f"{m.group(1)}max_turns: {value}\n"
                return "".join(lines), True
        lines.insert(i + 1, f"  max_turns: {value}\n")
        return "".join(lines), True
    if text and not text.endswith("\n"):
        text += "\n"
    return text + f"agent:\n  max_turns: {value}\n", True


def read_agent_max_turns(text: str) -> str | None:
    """Return the ``agent.max_turns`` value, or None when absent."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not _AGENT.match(line + "\n"):
            continue
        for j in range(i + 1, len(lines)):
            if lines[j].strip() and not lines[j][0].isspace():
                break
            m = _MAX_TURNS.match(lines[j] + "\n")
            if m:
                return m.group(2).strip()
        return None
    return None


def read_model_default(text: str) -> str | None:
    """Return the top-level ``model.default`` alias, or None when absent."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not _MODEL.match(line + "\n"):
            continue
        for j in range(i + 1, len(lines)):
            if lines[j].strip() and not lines[j][0].isspace():
                break
            m = _DEFAULT.match(lines[j])
            if m:
                return m.group(1).strip().strip("\"'")
        return None
    return None


def target_for(name: str, mapping: dict, current: str,
               model_default: str | None = None) -> int | None:
    """Resolve the target cap for a profile, or None if excluded."""
    for pat in mapping.get("exclude_globs", []):
        if fnmatch.fnmatch(name, pat):
            return None
    override = mapping.get("overrides", {}).get(name)
    if override is not None:
        return int(override)
    floor = int(mapping.get("min_max_turns", 0) or 0)
    tier_floors = mapping.get("tier_floors", {}) or {}
    if model_default and model_default in tier_floors:
        floor = int(tier_floors[model_default])
    try:
        cur = int(current)
    except (TypeError, ValueError):
        return floor
    return max(cur, floor)


def managed_profiles(profiles_dir: Path, mapping: dict) -> list[Path]:
    """Return the config.yaml paths for every managed profile glob."""
    globs = mapping.get("managed_globs") or ["worker-*", "manager"]
    seen: dict[str, Path] = {}
    for g in globs:
        for cfg in profiles_dir.glob(f"{g}/config.yaml"):
            seen[cfg.parent.name] = cfg
    return [seen[k] for k in sorted(seen)]


def plan(mapping: dict, profiles_dir: Path) -> list[tuple[str, str, int]]:
    """Return [(profile, current, target)] for managed profiles."""
    out = []
    for cfg in managed_profiles(profiles_dir, mapping):
        name = cfg.parent.name
        text = cfg.read_text()
        cur = read_agent_max_turns(text) or "?"
        target = target_for(name, mapping, cur, read_model_default(text))
        if target is None:
            continue
        out.append((name, cur, target))
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--map", required=True)
    ap.add_argument("--profiles-dir", default=str(Path.home() / ".hermes/profiles"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    mapping = json.loads(Path(args.map).read_text())
    profiles_dir = Path(args.profiles_dir).expanduser()
    rows = plan(mapping, profiles_dir)
    drift = [(n, c, t) for n, c, t in rows if str(c) != str(t)]

    changed = []
    if args.apply:
        for name, _cur, target in drift:
            cfg = profiles_dir / name / "config.yaml"
            new, ch = set_agent_max_turns(cfg.read_text(), target)
            if ch:
                cfg.write_text(new)
                changed.append(name)

    if args.json:
        print(json.dumps({"managed": len(rows), "drift": drift, "changed": changed}))
    else:
        print(f"worker caps: {len(rows)} managed, {len(drift)} drifted"
              + (f", {len(changed)} applied" if args.apply else ""))
        for n, c, t in drift:
            print(f"  {n}: {c} -> {t}")

    if args.check and drift:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
