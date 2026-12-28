#!/usr/bin/env python3
"""fleet_readiness.py — single-machine and failover readiness report.

Reads state/fleet/placement.json and reports, per node: its capabilities, the
singletons it can host, and the minimum set of nodes required to cover every
singleton. Also reports the gaps that must be closed for one node to be
self-sufficient.

Usage: fleet_readiness.py [--placement PATH] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT = ROOT / "state" / "fleet" / "placement.json"


def load(path: str | None) -> dict:
    return json.loads(Path(path or DEFAULT).read_text(encoding="utf-8"))


def analyze(placement: dict) -> dict:
    caps = placement.get("node_capabilities") or {}
    singletons = placement.get("singletons") or {}
    required = {
        name: set(spec.get("required_capabilities") or [])
        for name, spec in singletons.items()
    }
    per_node = {}
    for node, node_caps in sorted(caps.items()):
        nc = set(node_caps)
        per_node[node] = {
            "capabilities": sorted(nc),
            "can_host": sorted(n for n, req in required.items() if req <= nc),
            "cannot_host": {
                n: sorted(req - nc) for n, req in required.items() if not req <= nc
            },
        }
    remaining = set(singletons)
    chosen: list[str] = []
    while remaining:
        best = max(caps, key=lambda n: (
            len({s for s in remaining if required[s] <= set(caps[n])}),
            len(caps[n]), n))
        covers = {s for s in remaining if required[s] <= set(caps[best])}
        if not covers:
            break
        chosen.append(best)
        remaining -= covers
    min_set = chosen if not remaining else None
    single = sorted(n for n in caps
                    if all(required[name] <= set(caps[n]) for name in singletons))
    by_caps = sorted(caps, key=lambda n: (-len(caps[n]), n))
    top = by_caps[0] if by_caps else None
    gaps = {}
    if top:
        gaps = {name: sorted(required[name] - set(caps[top]))
                for name in singletons if not required[name] <= set(caps[top])}
    return {
        "anchor": (placement.get("anchor") or {}).get("active"),
        "keep_always_on": (placement.get("anchor") or {}).get("keep_always_on", []),
        "singletons": {
            name: {"active": s.get("active"),
                   "candidates": s.get("candidates", []),
                   "required_capabilities": sorted(s.get("required_capabilities") or [])}
            for name, s in singletons.items()},
        "per_node": per_node,
        "single_node_capable": single,
        "minimum_node_set": min_set,
        "minimum_node_count": len(min_set) if min_set else None,
        "top_node": top,
        "one_node_gaps_for_top": gaps,
        "all_singletons_covered_by_minimum_set": not remaining,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--placement", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    report = analyze(load(args.placement))
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    print(f"anchor={report['anchor']} keep_always_on={','.join(report['keep_always_on'])}")
    for name, spec in report["singletons"].items():
        print(f"  {name:18} active={spec['active']:12} candidates={','.join(spec['candidates'])}")
    for node, info in report["per_node"].items():
        print(f"  {node:12} host={','.join(info['can_host']) or '-'}")
    print(f"single_node_capable: {report['single_node_capable'] or 'none'}")
    print(f"minimum_node_set: {report['minimum_node_set']} (count={report['minimum_node_count']})")
    print(f"top_node={report['top_node']} gaps={report['one_node_gaps_for_top']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
