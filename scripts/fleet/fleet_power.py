#!/usr/bin/env python3
"""fleet_power.py — power state, safe-to-power-off policy, and wake commands.

Reads ``state/fleet/power.json`` (or ``$HERMES_POWER_FILE``), cross-checks it
against ``state/fleet/placement.json`` and the fleet roster, and refuses unsafe
power-off actions:

  * anchor/keeper nodes and any node with keep_always_on=true are never stopped;
  * a node holding an active singleton in placement.json is never stopped;
  * a node with an active coordinator lease is never stopped (pass the lease
    snapshot with --leases/--leases-json);
  * a node with unique_data requires --confirm-conditions (or an explicit
    --confirm-data-copied flag) before it can be stopped;
  * nodes with declared conditions require --confirm-conditions before stop.

The default action is a DRY RUN: it prints the exact ssh command and exits.
Nothing is executed unless --apply is passed explicitly.

Usage:
  fleet_power.py status [--json] [--leases FILE] [--confirm-conditions]
  fleet_power.py check [--config PATH] [--placement PATH] [--nodes PATH] [--json]
  fleet_power.py poweroff NODE [--dry-run|--apply] [--ssh-host HOST] [--leases FILE] [--confirm-conditions] [--confirm-data-copied] [--json]
  fleet_power.py wake NODE [--dry-run|--apply] [--broadcast ADDR] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DEFAULT_POWER = ROOT / "state" / "fleet" / "power.json"
DEFAULT_PLACEMENT = ROOT / "state" / "fleet" / "placement.json"
DEFAULT_NODES = ROOT / "state" / "fleet" / "nodes.json"
VALID_CLASSES = {"anchor", "keeper", "worker", "standby", "off"}


class PowerError(ValueError):
    """Power config missing or unreadable."""


def _path(env: str, default: Path) -> Path:
    val = os.environ.get(env)
    return Path(val) if val else default


def load_power(path: str | os.PathLike | None = None) -> dict[str, Any]:
    p = Path(path) if path is not None else _path("HERMES_POWER_FILE", DEFAULT_POWER)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PowerError(f"power file not found: {p}") from exc
    except (OSError, ValueError) as exc:
        raise PowerError(f"power file unreadable: {p}: {exc}") from exc
    if not isinstance(data, dict):
        raise PowerError(f"power file must be a JSON object: {p}")
    return data


def load_placement(path: str | os.PathLike | None = None) -> dict[str, Any] | None:
    p = Path(path) if path is not None else _path("HERMES_PLACEMENT_FILE", DEFAULT_PLACEMENT)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_nodes(path: str | os.PathLike | None = None) -> set[str]:
    p = Path(path) if path is not None else DEFAULT_NODES
    if not p.is_file():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    out: set[str] = set()
    if isinstance(data, dict):
        raw = data.get("nodes") or []
    elif isinstance(data, list):
        raw = data
    else:
        raw = []
    for item in raw:
        if isinstance(item, dict) and item.get("id"):
            out.add(str(item["id"]))
        elif isinstance(item, str):
            out.add(item)
    return out


def _placement_active_by_node(placement: dict[str, Any] | None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not isinstance(placement, dict):
        return out
    for name, spec in (placement.get("singletons") or {}).items():
        if isinstance(spec, dict) and spec.get("active"):
            out.setdefault(str(spec["active"]), []).append(name)
    return out


def validate_power(
    power: dict[str, Any],
    *,
    placement: dict[str, Any] | None = None,
    nodes: Any = None,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(power, dict):
        return ["power must be a JSON object"]
    if power.get("version") != 1:
        errors.append(f"power.version must be 1, got {power.get('version')!r}")

    node_map = power.get("nodes")
    if not isinstance(node_map, dict) or not node_map:
        errors.append("power.nodes must be a non-empty object")
        node_map = {}

    roster = set(nodes or [])
    if roster:
        for name in sorted(set(node_map) - roster):
            errors.append(f"power.nodes declares unknown fleet node {name!r}")
        for name in sorted(roster - set(node_map)):
            errors.append(f"fleet node {name!r} is missing from power.nodes")

    anchors: list[str] = []
    keep_flags: list[str] = []
    for name, entry in node_map.items():
        where = f"nodes.{name}"
        if not isinstance(entry, dict):
            errors.append(f"{where} must be an object")
            continue
        cls = entry.get("power_class")
        if cls not in VALID_CLASSES:
            errors.append(f"{where}.power_class {cls!r} must be one of {sorted(VALID_CLASSES)}")
        if cls == "anchor":
            anchors.append(name)
        keep = entry.get("keep_always_on")
        if not isinstance(keep, bool):
            errors.append(f"{where}.keep_always_on must be a boolean")
        elif keep:
            keep_flags.append(name)
        caps = entry.get("capabilities")
        if caps is not None and not isinstance(caps, list):
            errors.append(f"{where}.capabilities must be a list")
        if not isinstance(entry.get("unique_data", []), list):
            errors.append(f"{where}.unique_data must be a list")
        if not isinstance(entry.get("allowed_to_poweroff_when", []), list):
            errors.append(f"{where}.allowed_to_poweroff_when must be a list")
        wol = entry.get("wake_on_lan")
        if wol is not None and not isinstance(wol, dict):
            errors.append(f"{where}.wake_on_lan must be an object")

    top_anchor = power.get("anchor")
    if top_anchor not in node_map:
        errors.append(f"power.anchor {top_anchor!r} is not declared in power.nodes")
    if len(anchors) != 1:
        errors.append(f"power.nodes must declare exactly one power_class=anchor, got {anchors}")
    elif top_anchor in node_map and anchors[0] != top_anchor:
        errors.append(
            f"power.anchor {top_anchor!r} does not match power_class=anchor node {anchors[0]!r}"
        )

    keep_top = power.get("keep_always_on")
    if not isinstance(keep_top, list) or not keep_top:
        errors.append("power.keep_always_on must be a non-empty list")
    else:
        if len(keep_top) != len(set(keep_top)):
            errors.append("power.keep_always_on contains duplicates")
        for name in keep_top:
            if name not in node_map:
                errors.append(f"power.keep_always_on names unknown node {name!r}")
            elif node_map.get(name, {}).get("keep_always_on") is not True:
                errors.append(
                    f"power.keep_always_on includes {name} but nodes.{name}.keep_always_on is not true"
                )
        for name in sorted(set(keep_flags) - set(keep_top)):
            errors.append(
                f"nodes.{name}.keep_always_on is true but missing from power.keep_always_on"
            )
        if top_anchor and top_anchor not in keep_top:
            errors.append(f"power.anchor {top_anchor!r} must be in power.keep_always_on")

    placement_caps = (placement or {}).get("node_capabilities") or {}
    for name, entry in node_map.items():
        if not isinstance(entry, dict):
            continue
        if name in placement_caps and "capabilities" in entry:
            if sorted(entry["capabilities"]) != sorted(placement_caps[name]):
                errors.append(
                    f"nodes.{name}.capabilities disagrees with placement.node_capabilities"
                )

    if isinstance(placement, dict):
        p_anchor = (placement.get("anchor") or {}).get("active")
        if p_anchor and top_anchor != p_anchor:
            errors.append(
                f"power.anchor {top_anchor!r} disagrees with placement.anchor.active {p_anchor!r}"
            )
        active = _placement_active_by_node(placement)
        for name, singletons in sorted(active.items()):
            entry = node_map.get(name)
            if isinstance(entry, dict) and entry.get("keep_always_on") is not True:
                errors.append(
                    f"node {name} holds active singleton(s) {singletons} but keep_always_on is not true"
                )
            if isinstance(entry, dict) and entry.get("power_class") == "off":
                errors.append(
                    f"node {name} holds active singleton(s) {singletons} but power_class is off"
                )

    devices = power.get("devices", {})
    if devices is not None and not isinstance(devices, dict):
        errors.append("power.devices must be an object")
    elif isinstance(devices, dict):
        for name, entry in devices.items():
            if not isinstance(entry, dict):
                errors.append(f"devices.{name} must be an object")
                continue
            if entry.get("power_class") not in VALID_CLASSES:
                errors.append(
                    f"devices.{name}.power_class {entry.get('power_class')!r} is invalid"
                )
    return errors


def _load_leases(path: str | None) -> dict[str, Any]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file():
        raise PowerError(f"leases file not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PowerError(f"leases file unreadable: {p}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def active_lease_nodes(leases: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    raw = leases.get("leases") if isinstance(leases, dict) else None
    if not isinstance(raw, list):
        return out
    for lease in raw:
        if not isinstance(lease, dict):
            continue
        status = lease.get("status")
        if status is not None and status != "active":
            continue
        node = lease.get("node")
        if node:
            out.add(str(node))
    return out


def assess_node(
    node: str,
    power: dict[str, Any],
    *,
    placement: dict[str, Any] | None = None,
    active_leases: set[str] | None = None,
    conditions_confirmed: bool = False,
    data_copied_confirmed: bool = False,
) -> dict[str, Any]:
    """Return the safe-to-power-off assessment for a declared node or device."""
    entry = (power.get("nodes") or {}).get(node)
    devices = power.get("devices") or {}
    is_device = False
    if not isinstance(entry, dict):
        entry = devices.get(node) if isinstance(devices, dict) else None
        is_device = isinstance(entry, dict)
    if not isinstance(entry, dict):
        return {
            "node": node,
            "known": False,
            "safe_to_poweroff": False,
            "reasons": ["unknown_node"],
            "conditions": [],
            "recommended_action": None,
        }

    reasons: list[str] = []
    if entry.get("keep_always_on") is True:
        reasons.append("keep_always_on")
    if entry.get("power_class") in {"anchor", "keeper"}:
        reasons.append(f"power_class:{entry.get('power_class')}")
    if not is_device and isinstance(placement, dict):
        held = _placement_active_by_node(placement).get(node, [])
        for singleton in held:
            reasons.append(f"active_singleton:{singleton}")
    if active_leases and node in active_leases:
        reasons.append("active_lease")
    if entry.get("recommended_action") == "keep_on":
        reasons.append("recommended_action:keep_on")
    unique = entry.get("unique_data") or []
    if unique and not data_copied_confirmed and not conditions_confirmed:
        reasons.append("unique_data_requires_copy_confirmation")
    conditions = entry.get("allowed_to_poweroff_when") or []
    if conditions and not conditions_confirmed:
        reasons.append("conditions_required")
    # Already-off nodes need no action but are trivially safe.
    already_off = entry.get("power_class") == "off"
    safe = (not reasons) or (already_off and not active_leases)
    return {
        "node": node,
        "known": True,
        "power_class": entry.get("power_class"),
        "keep_always_on": bool(entry.get("keep_always_on")),
        "safe_to_poweroff": safe,
        "already_off": already_off,
        "reasons": [] if already_off else reasons,
        "conditions": conditions,
        "unique_data": unique,
        "recommended_action": entry.get("recommended_action"),
        "notes": entry.get("notes", ""),
        "wake_on_lan": entry.get("wake_on_lan") or {},
        "is_device": is_device,
    }


def status_payload(
    power: dict[str, Any],
    *,
    placement: dict[str, Any] | None = None,
    active_leases: set[str] | None = None,
    conditions_confirmed: bool = False,
) -> dict[str, Any]:
    nodes = {}
    for name in sorted((power.get("nodes") or {})):
        nodes[name] = assess_node(
            name,
            power,
            placement=placement,
            active_leases=active_leases,
            conditions_confirmed=conditions_confirmed,
        )
    devices = {}
    for name in sorted((power.get("devices") or {})):
        devices[name] = assess_node(
            name,
            power,
            placement=placement,
            active_leases=active_leases,
            conditions_confirmed=conditions_confirmed,
        )
    return {
        "anchor": power.get("anchor"),
        "keep_always_on": power.get("keep_always_on", []),
        "nodes": nodes,
        "devices": devices,
        "safe_to_poweroff": sorted(
            n for n, a in {**nodes, **devices}.items() if a.get("safe_to_poweroff")
        ),
    }


def _poweroff_command(node: str, ssh_host: str | None = None) -> list[str]:
    target = ssh_host or node
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        target,
        "sudo",
        "systemctl",
        "poweroff",
    ]


def _wol_packet(mac: str) -> bytes:
    parts = mac.replace("-", ":").split(":")
    if len(parts) != 6 or any(len(p) != 2 for p in parts):
        raise PowerError(f"invalid MAC address: {mac!r}")
    raw = bytes(int(p, 16) for p in parts)
    return b"\xff" * 6 + raw * 16


def wake_node(node: str, power: dict[str, Any], *, apply: bool = False,
              broadcast: str = "255.255.255.255", port: int = 9) -> dict[str, Any]:
    entry = (power.get("nodes") or {}).get(node) or (power.get("devices") or {}).get(node)
    if not isinstance(entry, dict):
        return {"ok": False, "node": node, "error": "unknown_node", "applied": False}
    wol = entry.get("wake_on_lan") or {}
    method = str(wol.get("method") or "none").lower()
    mac = str(wol.get("mac") or "")
    if method != "wol" or not mac:
        return {
            "ok": False,
            "node": node,
            "error": "wake_on_lan_not_configured",
            "applied": False,
        }
    packet = _wol_packet(mac)
    result = {
        "ok": True,
        "node": node,
        "method": "wol",
        "mac": mac,
        "broadcast": broadcast,
        "port": port,
        "applied": False,
    }
    if not apply:
        return result
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.sendto(packet, (broadcast, port))
        result["applied"] = True
    except OSError as exc:
        result.update(ok=False, error=str(exc))
    return result


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    st = sub.add_parser("status", help="show node power classes and safe-to-off plan")
    st.add_argument("--config", default=None)
    st.add_argument("--placement", default=None)
    st.add_argument("--nodes", default=None)
    st.add_argument("--leases", default=None)
    st.add_argument("--json", action="store_true")

    chk = sub.add_parser("check", help="validate power/placement invariants")
    chk.add_argument("--config", default=None)
    chk.add_argument("--placement", default=None)
    chk.add_argument("--nodes", default=None)
    chk.add_argument("--json", action="store_true")

    po = sub.add_parser("poweroff", help="guarded power-off (dry-run by default)")
    po.add_argument("node")
    mode = po.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=False)
    mode.add_argument("--apply", action="store_true", default=False)
    po.add_argument("--ssh-host", default=None)
    po.add_argument("--leases", default=None)
    po.add_argument("--config", default=None)
    po.add_argument("--placement", default=None)
    po.add_argument("--confirm-conditions", action="store_true")
    po.add_argument("--confirm-data-copied", action="store_true")
    po.add_argument("--json", action="store_true")

    wk = sub.add_parser("wake", help="Wake-on-LAN (dry-run by default)")
    wk.add_argument("node")
    wmode = wk.add_mutually_exclusive_group()
    wmode.add_argument("--dry-run", action="store_true", default=False)
    wmode.add_argument("--apply", action="store_true", default=False)
    wk.add_argument("--config", default=None)
    wk.add_argument("--broadcast", default="255.255.255.255")
    wk.add_argument("--port", type=int, default=9)
    wk.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    try:
        power = load_power(args.config)
        placement = load_placement(getattr(args, "placement", None))
        roster = load_nodes(getattr(args, "nodes", None))
    except PowerError as exc:
        print(json.dumps({"ok": False, "errors": [str(exc)]}) if getattr(args, "json", False)
              else f"FAIL: {exc}", file=sys.stderr if not getattr(args, "json", False) else sys.stdout)
        return 1

    if args.cmd == "check":
        errors = validate_power(power, placement=placement, nodes=roster)
        if args.json:
            print(json.dumps({"ok": not errors, "errors": errors}, indent=2))
        elif errors:
            for err in errors:
                print(f"FAIL: {err}", file=sys.stderr)
        else:
            print(
                f"power ok: anchor={power.get('anchor')} "
                f"keep_always_on={','.join(power.get('keep_always_on', []))} "
                f"nodes={len(power.get('nodes') or {})}"
            )
        return 1 if errors else 0

    if args.cmd == "status":
        try:
            leases = active_lease_nodes(_load_leases(args.leases))
        except PowerError as exc:
            print(f"FAIL: {exc}", file=sys.stderr)
            return 1
        payload = status_payload(
            power,
            placement=placement,
            active_leases=leases,
            conditions_confirmed=False,
        )
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"anchor={payload['anchor']} keep_always_on={','.join(payload['keep_always_on'])}")
            for name, item in {**payload["nodes"], **payload["devices"]}.items():
                mark = "SAFE" if item["safe_to_poweroff"] else "BLOCKED"
                reasons = ",".join(item["reasons"]) or "-"
                print(
                    f"  {name:12} {str(item.get('power_class') or '?'):8} "
                    f"{mark:7} action={item.get('recommended_action') or '-':28} "
                    f"blocked_by={reasons}"
                )
        return 0

    if args.cmd == "poweroff":
        try:
            leases = active_lease_nodes(_load_leases(args.leases))
        except PowerError as exc:
            print(f"FAIL: {exc}", file=sys.stderr)
            return 1
        assess = assess_node(
            args.node,
            power,
            placement=placement,
            active_leases=leases,
            conditions_confirmed=bool(args.confirm_conditions),
            data_copied_confirmed=bool(args.confirm_data_copied),
        )
        command = _poweroff_command(args.node, args.ssh_host)
        result = {
            "ok": assess["safe_to_poweroff"],
            "action": "poweroff",
            "node": args.node,
            "apply": bool(args.apply),
            "dry_run": not bool(args.apply),
            "command": command,
            "assessment": assess,
        }
        if not assess["safe_to_poweroff"]:
            result["error"] = "blocked"
        elif args.apply:
            try:
                proc = subprocess.run(command, capture_output=True, text=True, timeout=60)
                result["returncode"] = proc.returncode
                result["stdout"] = proc.stdout[-2000:]
                result["stderr"] = proc.stderr[-2000:]
                result["ok"] = proc.returncode == 0
            except (OSError, subprocess.SubprocessError) as exc:
                result.update(ok=False, error=str(exc))
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            if result["ok"]:
                verb = "WOULD RUN" if not args.apply else "RAN"
                print(f"{verb}: {' '.join(command)}")
            else:
                print(
                    f"REFUSED {args.node}: blocked_by={','.join(assess['reasons']) or result.get('error')}",
                    file=sys.stderr,
                )
                if assess.get("conditions"):
                    print(
                        "  conditions: " + "; ".join(assess["conditions"]),
                        file=sys.stderr,
                    )
        return 0 if result["ok"] else 2

    if args.cmd == "wake":
        result = wake_node(
            args.node,
            power,
            apply=bool(args.apply),
            broadcast=args.broadcast,
            port=args.port,
        )
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        elif result.get("ok"):
            print(
                f"WOULD WAKE {args.node} ({result['mac']}) via {result['broadcast']}:{result['port']}"
                if not args.apply
                else f"WOKE {args.node} ({result['mac']})"
            )
        else:
            print(f"REFUSED wake {args.node}: {result.get('error')}", file=sys.stderr)
        return 0 if result.get("ok") else 2

    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
