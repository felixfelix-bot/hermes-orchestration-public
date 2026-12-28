#!/usr/bin/env python3
"""compaction_config_apply.py — V4.1 context-registry alias seeder.

HISTORY: this script used to ALSO write `compression.hygiene_hard_message_limit`
into the live root/manager configs — imperatively, computed from the live
`model.context_length`. That made it a SECOND writer for a managed key and, when
the live context_length was stale (262144 vs the desired 1048576), it clobbered
the config-as-code value (desired 8192 -> live 2048) — the drift that made the
gateway compact far too often.

The valve and `model.context_length` are now config-as-code:
`config/desired/base/config.yaml` + `config/desired/profiles/*.delta.yaml`,
reconciled by `configctl` (single writer). See
docs/PLAN-compaction-governor-consolidation.md. This script is reduced to
seeding the model->window registry aliases (not a compaction knob).

Usage:
  compaction_config_apply.py --registry model_context_registry.json \
                             --alias deepseek/deepseek-flash:1048576 [...]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def apply_registry(path: Path, aliases: dict[str, int]) -> int:
    try:
        data = json.loads(path.read_text())
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    changes = 0
    for k, v in aliases.items():
        if data.get(k) != v:
            data[k] = v
            changes += 1
    if changes:
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    return changes


def _parse_aliases(items: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for it in items or []:
        if ":" not in it:
            continue
        k, v = it.rsplit(":", 1)
        try:
            out[k] = int(v)
        except ValueError:
            continue
    return out


def main(argv) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry")
    ap.add_argument("--alias", action="append", default=[])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    reg = None
    if args.registry:
        aliases = _parse_aliases(args.alias)
        reg = apply_registry(Path(args.registry).expanduser(), aliases)
    if args.json:
        print(json.dumps({"registry": reg}, indent=1))
    elif reg is not None:
        print(f"compaction_config_apply: registry: {reg} change(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
