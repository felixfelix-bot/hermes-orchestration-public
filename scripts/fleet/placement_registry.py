#!/usr/bin/env python3
"""placement_registry.py — essential fleet singletons as config-as-code.

Reads ``state/fleet/placement.json`` (or ``$HERMES_PLACEMENT_FILE``), validates
the placement invariants, and exposes small query helpers for roles/scripts.

Invariants (fail closed):
  * every singleton has exactly one active holder;
  * the active holder is one of its candidates;
  * the active holder and every candidate satisfy every required capability;
  * every node referenced is declared in ``node_capabilities`` (and, when
    provided, in the fleet roster);
  * lease names are unique and, when roles.json is provided, present there;
  * the shared-router active holder matches router.json's pin when provided.

Usage:
  placement_registry.py check [--config PATH] [--nodes PATH] [--roles PATH] [--router PATH] [--json]
  placement_registry.py status [--config PATH] [--json]
  placement_registry.py active SINGLETON [--config PATH]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "state" / "fleet" / "placement.json"
REQUIRED_SINGLETON_FIELDS = (
    "lease",
    "active",
    "candidates",
    "required_capabilities",
    "standby",
)
VALID_STANDBY = {"warm", "cold", "capable", "capability-only", "all", "none"}


class PlacementError(ValueError):
    """Placement file missing or unreadable."""


def config_path(path: str | os.PathLike | None = None) -> Path:
    if path is not None:
        return Path(path)
    env = os.environ.get("HERMES_PLACEMENT_FILE")
    return Path(env) if env else DEFAULT_CONFIG


def load(path: str | os.PathLike | None = None) -> dict[str, Any]:
    p = config_path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PlacementError(f"placement file not found: {p}") from exc
    except (OSError, ValueError) as exc:
        raise PlacementError(f"placement file unreadable: {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise PlacementError(f"placement file must be a JSON object: {p}")
    return data


def _node_ids(nodes: Any) -> set[str]:
    if nodes is None:
        return set()
    if isinstance(nodes, dict):
        if "node_capabilities" in nodes and "nodes" not in nodes:
            return set(nodes.get("node_capabilities") or {})
        raw = nodes.get("nodes") or []
    else:
        raw = nodes
    out: set[str] = set()
    for item in raw:
        if isinstance(item, dict) and item.get("id"):
            out.add(str(item["id"]))
        elif isinstance(item, str):
            out.add(item)
    return out


def _role_leases(roles: Any) -> set[str]:
    if not isinstance(roles, dict):
        return set()
    singletons = roles.get("singletons")
    if not isinstance(singletons, dict):
        return set()
    return {
        str(item.get("lease"))
        for item in singletons.values()
        if isinstance(item, dict) and item.get("lease")
    }


def validate(
    placement: dict[str, Any],
    *,
    nodes: Any = None,
    roles: Any = None,
    router: Any = None,
) -> list[str]:
    """Return a list of human-readable invariant violations (empty = valid)."""
    errors: list[str] = []
    if not isinstance(placement, dict):
        return ["placement must be a JSON object"]
    if placement.get("version") != 1:
        errors.append(f"placement.version must be 1, got {placement.get('version')!r}")

    caps = placement.get("node_capabilities")
    if not isinstance(caps, dict) or not caps:
        errors.append("placement.node_capabilities must be a non-empty object")
        caps = {}
    for node, items in caps.items():
        if not isinstance(items, list) or not all(
            isinstance(c, str) and c.startswith("cap:") for c in items
        ):
            errors.append(
                f"node_capabilities.{node} must be a list of cap:* strings"
            )
        elif len(items) != len(set(items)):
            errors.append(f"node_capabilities.{node} has duplicate capabilities")

    roster = _node_ids(nodes)
    if roster:
        for node in sorted(set(caps) - roster):
            errors.append(f"node_capabilities declares unknown fleet node {node!r}")
        for node in sorted(roster - set(caps)):
            errors.append(f"fleet node {node!r} is missing from node_capabilities")

    anchor = placement.get("anchor")
    if not isinstance(anchor, dict):
        errors.append("placement.anchor must be an object")
    else:
        act = anchor.get("active")
        if act not in caps:
            errors.append(f"anchor.active {act!r} is not declared in node_capabilities")
        acands = anchor.get("candidates")
        if not isinstance(acands, list) or not acands:
            errors.append("anchor.candidates must be a non-empty list")
        else:
            if act not in acands:
                errors.append(f"anchor.active {act!r} is not in anchor.candidates")
            for cand in acands:
                if cand not in caps:
                    errors.append(f"anchor candidate {cand!r} is not a declared node")
        areq = anchor.get("required_capabilities") or []
        if act in caps:
            missing = set(areq) - set(caps.get(act, []))
            if missing:
                errors.append(
                    f"anchor.active {act} lacks required capabilities {sorted(missing)}"
                )
        keep = anchor.get("keep_always_on")
        if not isinstance(keep, list) or not keep:
            errors.append("anchor.keep_always_on must be a non-empty list")
        else:
            for node in keep:
                if node not in caps:
                    errors.append(f"anchor.keep_always_on names unknown node {node!r}")

    singletons = placement.get("singletons")
    if not isinstance(singletons, dict) or not singletons:
        errors.append("placement.singletons must be a non-empty object")
        singletons = {}

    leases_seen: dict[str, str] = {}
    role_lease_set = _role_leases(roles)
    for name, spec in singletons.items():
        where = f"singletons.{name}"
        if not isinstance(spec, dict):
            errors.append(f"{where} must be an object")
            continue
        for field in REQUIRED_SINGLETON_FIELDS:
            if field not in spec:
                errors.append(f"{where} is missing required field {field!r}")
        lease = spec.get("lease")
        if not isinstance(lease, str) or not lease:
            errors.append(f"{where}.lease must be a non-empty string")
        elif lease in leases_seen:
            errors.append(
                f"{where}.lease {lease!r} duplicates singletons.{leases_seen[lease]}"
            )
        else:
            leases_seen[lease] = name
            if role_lease_set and lease not in role_lease_set:
                errors.append(f"{where}.lease {lease!r} is not declared in roles.json")

        active = spec.get("active")
        if not isinstance(active, str) or not active:
            errors.append(f"{where}.active must be a single node id (got {active!r})")
        elif active not in caps:
            errors.append(f"{where}.active {active!r} is not a declared node")
        candidates = spec.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            errors.append(f"{where}.candidates must be a non-empty list")
            candidates = []
        elif len(candidates) != len(set(candidates)):
            errors.append(f"{where}.candidates contains duplicates")
        for cand in candidates:
            if cand not in caps:
                errors.append(f"{where} candidate {cand!r} is not a declared node")
        if isinstance(active, str) and candidates and active not in candidates:
            errors.append(f"{where}.active {active!r} is not in candidates")
        req = spec.get("required_capabilities")
        if not isinstance(req, list):
            errors.append(f"{where}.required_capabilities must be a list")
            req = []
        for cand in candidates:
            if cand in caps:
                missing = set(req) - set(caps.get(cand, []))
                if missing:
                    errors.append(
                        f"{where} candidate {cand} lacks required capabilities "
                        f"{sorted(missing)}"
                    )
        standby = spec.get("standby")
        if standby not in VALID_STANDBY:
            errors.append(
                f"{where}.standby {standby!r} must be one of {sorted(VALID_STANDBY)}"
            )

    router_active = None
    if isinstance(router, dict):
        router_active = router.get("active") or router.get("leader_pin")
    shared = singletons.get("shared-router") if isinstance(singletons, dict) else None
    if (
        router_active
        and isinstance(shared, dict)
        and shared.get("active") != router_active
    ):
        errors.append(
            "singletons.shared-router.active "
            f"{shared.get('active')!r} disagrees with router.json active {router_active!r}"
        )
    return errors


# ── query helpers ───────────────────────────────────────────────────────────

def capabilities(placement: dict[str, Any], node: str) -> list[str]:
    return list((placement.get("node_capabilities") or {}).get(node, []))


def has_capability(placement: dict[str, Any], node: str, cap: str) -> bool:
    return cap in capabilities(placement, node)


def active(placement: dict[str, Any], singleton: str) -> str:
    spec = (placement.get("singletons") or {}).get(singleton)
    if not isinstance(spec, dict) or not spec.get("active"):
        raise PlacementError(f"singleton {singleton!r} has no active holder")
    return str(spec["active"])


def candidates(placement: dict[str, Any], singleton: str) -> list[str]:
    spec = (placement.get("singletons") or {}).get(singleton)
    if not isinstance(spec, dict):
        raise PlacementError(f"singleton {singleton!r} is not declared")
    return list(spec.get("candidates") or [])


def is_active(placement: dict[str, Any], singleton: str, node: str) -> bool:
    try:
        return active(placement, singleton) == node
    except PlacementError:
        return False


def anchor(placement: dict[str, Any]) -> str:
    node = (placement.get("anchor") or {}).get("active")
    if not node:
        raise PlacementError("anchor.active is not declared")
    return str(node)


def keep_always_on(placement: dict[str, Any]) -> list[str]:
    return list((placement.get("anchor") or {}).get("keep_always_on") or [])


def active_by_node(placement: dict[str, Any]) -> dict[str, list[str]]:
    """Map node id -> list of singletons it actively holds."""
    out: dict[str, list[str]] = {}
    for name, spec in sorted((placement.get("singletons") or {}).items()):
        if isinstance(spec, dict) and spec.get("active"):
            out.setdefault(str(spec["active"]), []).append(name)
    return out


# ── CLI ─────────────────────────────────────────────────────────────────────

def _read_optional_json(path: str | None) -> Any:
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    chk = sub.add_parser("check", help="validate placement config")
    chk.add_argument("--config", default=None)
    chk.add_argument("--nodes", default=None)
    chk.add_argument("--roles", default=None)
    chk.add_argument("--router", default=None)
    chk.add_argument("--json", action="store_true")

    st = sub.add_parser("status", help="print the resolved placement")
    st.add_argument("--config", default=None)
    st.add_argument("--json", action="store_true")

    act = sub.add_parser("active", help="print the active holder of a singleton")
    act.add_argument("singleton")
    act.add_argument("--config", default=None)

    args = ap.parse_args(argv)
    try:
        placement = load(args.config)
    except PlacementError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "errors": [str(exc)]}))
        else:
            print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    if args.cmd == "active":
        try:
            print(active(placement, args.singleton))
        except PlacementError as exc:
            print(f"FAIL: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.cmd == "status":
        payload = {
            "ok": not validate(placement),
            "anchor": anchor(placement),
            "keep_always_on": keep_always_on(placement),
            "singletons": {
                name: spec.get("active")
                for name, spec in sorted((placement.get("singletons") or {}).items())
                if isinstance(spec, dict)
            },
            "capabilities": placement.get("node_capabilities", {}),
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"anchor={payload['anchor']} keep_always_on={','.join(payload['keep_always_on'])}")
            for name, holder in payload["singletons"].items():
                print(f"  {name:18} {holder}")
        return 0 if payload["ok"] else 1

    errors = validate(
        placement,
        nodes=_read_optional_json(args.nodes),
        roles=_read_optional_json(args.roles),
        router=_read_optional_json(args.router),
    )
    if args.json:
        print(json.dumps({"ok": not errors, "errors": errors}, indent=2))
    elif errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
    else:
        print(
            "placement ok: "
            f"{len(placement.get('singletons') or {})} singletons, "
            f"{len(placement.get('node_capabilities') or {})} nodes, "
            f"anchor={anchor(placement)}"
        )
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
