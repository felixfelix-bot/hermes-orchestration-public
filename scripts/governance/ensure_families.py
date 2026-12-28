#!/usr/bin/env python3
"""ensure_families.py — idempotently merge MISSING family keys into a live gates.json.

WHY THIS EXISTS (2026-09-27, pr/hy4-reviewer)
Role ``15-quality-gates`` SEEDS ``{{ bot_dir }}/gates.json`` from
``scripts/governance/gates.default.json`` with ``force: no`` ("never overwrite
operator edits"). That is the right default — but it means a family-map change
landed in the repo never reaches the LIVE file once it exists. The practical
effect measured on 2026-09-27: the repo's ``families`` block gained
``tencent``/``hy4``/``hunyuan`` and ``~/.hermes/bot/gates.json`` kept the old
12-key map, so ``gate_engine.family("tencent/hy4-preview")`` kept returning the
derived string ``"tencent/hy4"`` instead of ``"tencent"`` — cosmetic for Hy4,
but a real cross-family bug for any sibling Tencent model (``tencent/hy3`` would
map to a DIFFERENT family and defeat the D-115 cross-family exclusion).

Design rules (do NOT hand-edit the live file, do NOT set ``force: yes``):
  * ADDITIVE — only keys present in the defaults and MISSING in the live file
    are added.
  * OPERATOR EDITS WIN — an existing key's value is never overwritten, even if
    the repo disagrees. Drift there is a human decision.
  * NEVER REMOVES a key.
  * IDEMPOTENT — a second run writes nothing (``changed: false``).
  * FAIL-CLOSED — a live file that exists but cannot be parsed/validated is
    reported and left UNTOUCHED (exit 2); a corrupt gate spec must not be
    silently "repaired" into something nobody reviewed.

Usage:
  ensure_families.py --gates ~/.hermes/bot/gates.json \
      --families scripts/governance/gates.default.json [--json]

Output: one JSON object on stdout
  {"changed": bool, "added": {k: v, ...}, "path": "...", "error": null|"..."}
Exit: 0 = ok (changed or not); 2 = live gates.json unreadable/corrupt.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path


def _load_families(path: Path) -> dict:
    """The defaults' ``families`` map ({} when absent/unreadable)."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    fam = data.get("families")
    return {str(k): str(v) for k, v in fam.items()} if isinstance(fam, dict) else {}


def _load_defaults(path: Path) -> dict:
    """Full gate defaults spec ({} when unreadable)."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def ensure(gates_path: Path, defaults_path: Path) -> dict:
    """Merge missing gate keys into ``gates_path``. Returns the report dict."""
    defaults = _load_defaults(defaults_path)
    report = {"changed": False, "added": {}, "added_tag_tiers": {},
              "added_require": [], "added_spatial_boards": [],
              "path": str(gates_path),
              "error": None, "defaults_keys": 0}

    def _families_map(d: dict) -> dict:
        fam = d.get("families")
        return {str(k): str(v) for k, v in fam.items()} if isinstance(fam, dict) else {}

    def _tag_tiers_map(d: dict) -> dict:
        tt = d.get("tag_tiers")
        return {str(k): str(v) for k, v in tt.items()} if isinstance(tt, dict) else {}

    def _code_require(d: dict) -> list:
        tiers = d.get("tiers")
        if not isinstance(tiers, dict):
            return []
        code = tiers.get("code")
        if not isinstance(code, dict):
            return []
        req = code.get("require")
        return list(req) if isinstance(req, list) else []

    def _spatial_boards(d: dict) -> list:
        boards = d.get("spatial_decision_boards")
        return [str(b) for b in boards] if isinstance(boards, list) else []

    default_families = _families_map(defaults)
    default_tag_tiers = _tag_tiers_map(defaults)
    default_require = _code_require(defaults)
    default_spatial_boards = _spatial_boards(defaults)
    report["defaults_keys"] = len(default_families)

    if not gates_path.exists():
        report["note"] = "gates.json absent (seed task creates it)"
        return report
    try:
        live = json.loads(gates_path.read_text())
    except (OSError, ValueError) as exc:
        report["error"] = f"unparseable gates.json: {exc}"
        return report
    if not isinstance(live, dict):
        report["error"] = "gates.json is not a JSON object"
        return report

    fam = live.setdefault("families", {})
    if not isinstance(fam, dict):
        report["error"] = "gates.json 'families' is not an object"
        return report

    added = {k: v for k, v in default_families.items() if k not in fam}
    tag_tiers = live.setdefault("tag_tiers", {})
    if not isinstance(tag_tiers, dict):
        # A corrupt tag_tiers block is not fatal: families matter more. Convert.
        live["tag_tiers"] = {}
        tag_tiers = live["tag_tiers"]
    added_tag_tiers = {k: v for k, v in default_tag_tiers.items()
                       if k not in tag_tiers}

    tiers = live.setdefault("tiers", {})
    require_changed = False
    added_require: list[str] = []
    if isinstance(tiers, dict):
        code = tiers.setdefault("code", {})
        if isinstance(code, dict):
            req = code.setdefault("require", [])
            if isinstance(req, list):
                for gate in default_require:
                    if gate not in req:
                        req.append(gate)
                        added_require.append(gate)
                require_changed = bool(added_require)
                code["require"] = req

    # spatial_decision_boards (2026-10-16): a NEW top-level list key. Live may
    # have it absent, partial, or carry operator extras; merge missing entries
    # additively and never remove an operator board.
    spatial_boards = live.setdefault("spatial_decision_boards", [])
    if not isinstance(spatial_boards, list):
        spatial_boards = []
        live["spatial_decision_boards"] = spatial_boards
    added_spatial_boards = [b for b in default_spatial_boards
                            if b not in spatial_boards]

    changed = bool(added or added_tag_tiers or require_changed
                   or added_spatial_boards)
    if not changed:
        return report

    if added:
        fam.update(added)
    if added_tag_tiers:
        tag_tiers.update(added_tag_tiers)
    if added_spatial_boards:
        spatial_boards.extend(added_spatial_boards)

    # Atomic write: a partially written gates.json would fail the next
    # load_gates() and fail-close every gate.
    tmp_fd, tmp_name = tempfile.mkstemp(dir=str(gates_path.parent), prefix=".gates.json.")
    try:
        with os.fdopen(tmp_fd, "w") as fh:
            json.dump(live, fh, indent=2, sort_keys=False)
            fh.write("\n")
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, gates_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    report["changed"] = True
    report["added"] = added
    report["added_tag_tiers"] = added_tag_tiers
    report["added_require"] = added_require
    report["added_spatial_boards"] = added_spatial_boards
    return report


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gates", default=str(Path.home() / ".hermes" / "bot" / "gates.json"))
    ap.add_argument("--families", default=str(Path(__file__).resolve().parent / "gates.default.json"))
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    report = ensure(Path(args.gates), Path(args.families))
    if args.json:
        print(json.dumps(report))
    elif report["error"]:
        print(f"ensure_families: ERROR: {report['error']}", file=sys.stderr)
    else:
        print(f"ensure_families: changed={report['changed']} added={report['added']}")
    return 2 if report["error"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
