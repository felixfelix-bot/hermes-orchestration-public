#!/usr/bin/env python3
"""hermes_fleet_exporter.py — Prometheus exporter for Hermes fleet health.

Reads the existing bot-dir telemetry (no second state store, read-only) and
exposes the fleet's worker/lease/efficiency/pressure/state-health signals as
Prometheus text. Missing sources yield no fabricated values; every source that
is configured but failing is surfaced explicitly (``*_ok 0``).

Sources:
  * fleet_health.json (local) and peers/*.health.json (pushed by fleet_health)
  * fleet_heartbeat.json and peers/*.json (capacity-only heartbeats)
  * bleed_guard_state.json + .dispatch_frozen / .fleet_quarantine markers
  * fleet_interventions.jsonl (reaper / resync / deadman action counts)
  * coordinator_status.json (or --coordinator-url /v1/status) for leases
  * fleet_queue_state.json and logs/fleet-digest.md freshness
  * placement.json / router.json / power.json for singleton + power labels

Usage:
  hermes_fleet_exporter.py --serve --port 9104 --bot-dir ~/.hermes/bot
  hermes_fleet_exporter.py --once --bot-dir /path/to/bot     # Prometheus text
  hermes_fleet_exporter.py --once --json --bot-dir /tmp/bot  # structured dump
"""
from __future__ import annotations

import argparse
import json
import math
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DEFAULT_PORT = int(os.environ.get("HERMES_FLEET_EXPORTER_PORT", "9104"))
DEFAULT_FRESH_AFTER_S = float(os.environ.get("HERMES_FRESH_AFTER_S", "300"))
DEFAULT_QUEUE_STALE_S = float(os.environ.get("HERMES_QUEUE_STALE_S", "3600"))
DEFAULT_INTERVENTION_WINDOW_S = float(
    os.environ.get("HERMES_INTERVENTION_WINDOW_S", "3600")
)
HEARTBEAT_SKIP_SUFFIXES = (
    ".ownership.json",
    ".events.json",
    ".jsonl",
)
CATEGORY_KEYS = {
    "reaper": ("reap", "worktree-reap"),
    "resync": ("resync", "resurrect"),
    "deadman": ("deadman",),
}


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _esc(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _line(name: str, value: Any, labels: dict[str, Any] | None = None) -> str | None:
    f = _num(value)
    if f is None:
        return None
    if labels:
        inner = ",".join(
            f'{k}="{_esc(v)}"' for k, v in sorted(labels.items()) if v is not None
        )
        return f"{name}{{{inner}}} {f:g}"
    return f"{name} {f:g}"


def _resolve_placement(bot_dir: Path, explicit: str | None) -> dict[str, Any]:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    candidates.extend(
        [
            bot_dir / "placement.json",
            ROOT / "state" / "fleet" / "placement.json",
        ]
    )
    for p in candidates:
        if p.is_file():
            data = _read_json(p, None)
            if isinstance(data, dict):
                return data
    return {}


def _resolve_json(bot_dir: Path, filename: str, repo_rel: str) -> dict[str, Any]:
    for p in (bot_dir / filename, ROOT / repo_rel):
        if p.is_file():
            data = _read_json(p, None)
            if isinstance(data, dict):
                return data
    return {}


def _known_nodes(placement: dict[str, Any], bot_dir: Path) -> set[str]:
    caps = placement.get("node_capabilities")
    if isinstance(caps, dict) and caps:
        return set(str(k) for k in caps)
    nodes_doc = _read_json(bot_dir / "nodes.json", None)
    if not isinstance(nodes_doc, dict):
        nodes_doc = _read_json(ROOT / "state" / "fleet" / "nodes.json", {})
    out = set()
    for item in (nodes_doc or {}).get("nodes", []) if isinstance(nodes_doc, dict) else []:
        if isinstance(item, dict) and item.get("id"):
            out.add(str(item["id"]))
        elif isinstance(item, str):
            out.add(item)
    return out


def _node_records(bot_dir: Path) -> dict[str, dict[str, Any]]:
    """Return {node: record}, newest ts wins; health beats heartbeat on ties."""
    candidates: list[tuple[str, dict[str, Any], str]] = []

    def add(path: Path, kind: str) -> None:
        data = _read_json(path, None)
        if not isinstance(data, dict):
            return
        node = data.get("node")
        if not node:
            return
        ts = _num(data.get("ts"))
        if ts is None:
            return
        candidates.append((str(node), data, kind))

    local_health = bot_dir / "fleet_health.json"
    if local_health.is_file():
        add(local_health, "health")
    local_hb = bot_dir / "fleet_heartbeat.json"
    if local_hb.is_file():
        add(local_hb, "heartbeat")

    peers = bot_dir / "peers"
    if peers.is_dir():
        for f in sorted(peers.glob("*.json")):
            if f.name.endswith(HEARTBEAT_SKIP_SUFFIXES):
                continue
            kind = "health" if f.name.endswith(".health.json") else "heartbeat"
            add(f, kind)

    best: dict[str, tuple[tuple[float, int], dict[str, Any], str]] = {}
    for node, data, kind in candidates:
        ts = float(_num(data.get("ts")) or 0)
        rank = (ts, 1 if kind == "health" else 0)
        if node not in best or rank > best[node][0]:
            best[node] = (rank, data, kind)
    return {
        node: {"record": data, "source": kind, "ts": rank[0]}
        for node, (rank, data, kind) in best.items()
    }


def _local_node_name(bot_dir: Path, records: dict[str, dict[str, Any]]) -> str:
    fleet_cfg = _read_json(bot_dir / "fleet.json", {})
    if isinstance(fleet_cfg, dict) and fleet_cfg.get("node"):
        return str(fleet_cfg["node"])
    local = _read_json(bot_dir / "fleet_health.json", {})
    if isinstance(local, dict) and local.get("node"):
        return str(local["node"])
    return socket.gethostname()


def _coordinator_status(args: argparse.Namespace, bot_dir: Path) -> dict[str, Any] | None:
    path = None
    if getattr(args, "coordinator_file", None):
        path = Path(args.coordinator_file)
    else:
        candidate = bot_dir / "coordinator_status.json"
        if candidate.is_file():
            path = candidate
    if path is not None:
        data = _read_json(path, None)
        return data if isinstance(data, dict) else {"_error": "unreadable"}
    url = getattr(args, "coordinator_url", None) or os.environ.get(
        "HERMES_COORDINATOR_URL"
    )
    if not url:
        return None
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/v1/status", timeout=5) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        return data if isinstance(data, dict) else {"_error": "not_object"}
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {"_error": str(exc)}


def _systemd_active(unit: str) -> bool | None:
    try:
        out = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=3,
        ).stdout.strip()
        return out == "active"
    except (OSError, subprocess.SubprocessError):
        return None


def _intervention_counts(
    bot_dir: Path,
    now: float,
    window_s: float,
    local_node: str,
    known_nodes: set[str],
) -> dict[str, dict[str, int]] | None:
    ledger = bot_dir / "fleet_interventions.jsonl"
    if not ledger.is_file():
        return None
    counts: dict[str, dict[str, int]] = {}
    cutoff = now - window_s
    try:
        lines = ledger.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            entry = json.loads(line)
        except Exception:
            continue
        if not isinstance(entry, dict):
            continue
        ts = _num(entry.get("ts"))
        if ts is None or ts < cutoff:
            continue
        action = str(entry.get("action", "")).lower()
        cat = next(
            (name for name, needles in CATEGORY_KEYS.items()
             if any(n in action for n in needles)),
            None,
        )
        if cat is None:
            continue
        raw_node = entry.get("node")
        if not isinstance(raw_node, str) or not raw_node:
            target = entry.get("target")
            raw_node = target if isinstance(target, str) and target else None
        node = str(raw_node or local_node)
        bucket = counts.setdefault(node, {k: 0 for k in CATEGORY_KEYS})
        bucket[cat] += 1
    counts.setdefault(local_node, {k: 0 for k in CATEGORY_KEYS})
    return counts


def _component_active(record: dict[str, Any], names: tuple[str, ...]) -> bool | None:
    components = record.get("components")
    if not isinstance(components, dict):
        return None
    for name in names:
        entry = components.get(name)
        if entry is None:
            continue
        if isinstance(entry, dict):
            status = str(entry.get("status", "")).lower()
            if status in {"ok", "green", "up", "active", "healthy"}:
                return True
            if status in {"degraded", "warn", "warning"}:
                return False
            if status in {"down", "red", "failed", "error", "inactive"}:
                return False
            if isinstance(entry.get("active"), bool):
                return bool(entry["active"])
        elif isinstance(entry, bool):
            return entry
    return None


def collect_snapshot(
    bot_dir: str | os.PathLike,
    *,
    now: float | None = None,
    placement_path: str | None = None,
    fresh_after_s: float = DEFAULT_FRESH_AFTER_S,
    queue_stale_s: float = DEFAULT_QUEUE_STALE_S,
    intervention_window_s: float = DEFAULT_INTERVENTION_WINDOW_S,
    probe_services: bool = False,
    coordinator_file: str | None = None,
    coordinator_url: str | None = None,
) -> dict[str, Any]:
    bot = Path(bot_dir).expanduser()
    now = float(now if now is not None else time.time())
    placement = _resolve_placement(bot, placement_path)
    router = _resolve_json(bot, "router.json", "state/fleet/router.json")
    power = _resolve_json(bot, "power.json", "state/fleet/power.json")
    known = _known_nodes(placement, bot)
    records = _node_records(bot)
    if known:
        records = {n: r for n, r in records.items() if n in known or n != "localhost"}
    local_node = _local_node_name(bot, records)
    if local_node not in known and known:
        # Keep the local node in the known set for freshness accounting.
        known.add(local_node)

    args_ns = argparse.Namespace(
        coordinator_file=coordinator_file,
        coordinator_url=coordinator_url,
    )
    coordinator = _coordinator_status(args_ns, bot)

    bleed = _read_json(bot / "bleed_guard_state.json", {})
    if not isinstance(bleed, dict):
        bleed = {}
    frozen_marker = (bot / ".dispatch_frozen").exists()
    quarantine_marker = (bot / ".fleet_quarantine").exists()
    storm = bleed.get("storm_cycles")
    storm_cycles = len(storm) if isinstance(storm, (list, tuple)) else _num(storm)
    local_state = {
        "frozen": bool(bleed.get("frozen")) or frozen_marker,
        "quarantined": bool(bleed.get("quarantined")) or quarantine_marker,
        "storm_cycles": storm_cycles if storm_cycles is not None else 0,
    }
    intervention = _intervention_counts(
        bot, now, intervention_window_s, local_node, known
    )

    digest_candidates = [bot.parent / "logs" / "fleet-digest.md", bot / "fleet-digest.md"]
    digest_age = None
    for p in digest_candidates:
        if p.is_file():
            try:
                digest_age = max(0.0, now - p.stat().st_mtime)
            except OSError:
                digest_age = None
            break

    queue_state = bot / "fleet_queue_state.json"
    queue_age = None
    queue_size = None
    if queue_state.is_file():
        try:
            queue_age = max(0.0, now - queue_state.stat().st_mtime)
        except OSError:
            queue_age = None
        qdata = _read_json(queue_state, None)
        if isinstance(qdata, dict) and isinstance(qdata.get("tasks"), (dict, list)):
            queue_size = len(qdata["tasks"])

    nodes = sorted(known | set(records))
    snapshot_nodes: dict[str, dict[str, Any]] = {}
    for node in nodes:
        rec_info = records.get(node)
        record = rec_info["record"] if rec_info else None
        age = (now - rec_info["ts"]) if rec_info else None
        snapshot_nodes[node] = {
            "has_data": record is not None,
            "source": rec_info["source"] if rec_info else None,
            "age_s": round(age, 1) if age is not None else None,
            "fresh": bool(age is not None and age <= fresh_after_s),
            "record": record or {},
        }

    return {
        "now": now,
        "bot_dir": str(bot),
        "local_node": local_node,
        "known_nodes": sorted(known),
        "placement": placement,
        "router": router,
        "power": power,
        "nodes": snapshot_nodes,
        "coordinator": coordinator,
        "local_state": local_state,
        "interventions": intervention,
        "digest_age_s": digest_age,
        "queue_age_s": queue_age,
        "queue_size": queue_size,
        "queue_stale": bool(queue_age is not None and queue_age > queue_stale_s),
        "fresh_after_s": fresh_after_s,
        "sources": {
            "health": (bot / "fleet_health.json").is_file(),
            "peers": (bot / "peers").is_dir(),
            "interventions": (bot / "fleet_interventions.jsonl").is_file(),
            "bleed": (bot / "bleed_guard_state.json").is_file()
            or frozen_marker
            or quarantine_marker,
            "digest": digest_age is not None,
            "queue": queue_age is not None,
            "coordinator": coordinator is not None and "_error" not in coordinator,
        },
        "probe_services": probe_services,
    }


def render_metrics(snapshot: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    placement = snapshot.get("placement") or {}
    router = snapshot.get("router") or {}
    power = snapshot.get("power") or {}
    nodes = snapshot.get("nodes") or {}
    local_node = snapshot["local_node"]
    known = snapshot.get("known_nodes") or sorted(nodes)

    def add(name: str, value: Any, labels: dict[str, Any] | None = None) -> None:
        line = _line(name, value, labels)
        if line:
            lines.append(line)

    lines.append("# HELP hermes_fleet_exporter_up 1 when the exporter can render metrics")
    lines.append("# TYPE hermes_fleet_exporter_up gauge")
    add("hermes_fleet_exporter_up", 1)

    lines.append("# HELP hermes_fleet_collector_ok 1 when a telemetry source is present/readable")
    lines.append("# TYPE hermes_fleet_collector_ok gauge")
    for source, ok in sorted((snapshot.get("sources") or {}).items()):
        add("hermes_fleet_collector_ok", 1 if ok else 0, {"source": source})

    lines.append("# HELP hermes_fleet_known_nodes Number of fleet nodes known to placement/roster")
    lines.append("# TYPE hermes_fleet_known_nodes gauge")
    add("hermes_fleet_known_nodes", len(known))
    fresh_count = sum(1 for node in known if nodes.get(node, {}).get("fresh"))
    lines.append("# HELP hermes_fleet_fresh_count Number of known nodes with fresh telemetry")
    lines.append("# TYPE hermes_fleet_fresh_count gauge")
    add("hermes_fleet_fresh_count", fresh_count)

    root_node = None
    if isinstance(router, dict):
        root_node = router.get("active") or router.get("leader_pin")
    if not root_node and isinstance(placement, dict):
        root_node = ((placement.get("singletons") or {}).get("shared-router") or {}).get("active")
    if root_node:
        lines.append("# HELP hermes_fleet_pinned Whether the shared-router leader is pinned")
        lines.append("# TYPE hermes_fleet_pinned gauge")
        add("hermes_fleet_pinned", 1)
        lines.append("# HELP hermes_fleet_root Active shared-router/root node")
        lines.append("# TYPE hermes_fleet_root gauge")
        add("hermes_fleet_root", 1, {"node": root_node})

    if isinstance(placement, dict) and placement:
        lines.append("# HELP hermes_singleton_active Active essential singleton holder")
        lines.append("# TYPE hermes_singleton_active gauge")
        for name, spec in sorted((placement.get("singletons") or {}).items()):
            if isinstance(spec, dict) and spec.get("active"):
                add(
                    "hermes_singleton_active",
                    1,
                    {"singleton": name, "node": spec["active"]},
                )
        anchor = (placement.get("anchor") or {}).get("active")
        if anchor:
            lines.append("# HELP hermes_fleet_anchor Primary anchor node")
            lines.append("# TYPE hermes_fleet_anchor gauge")
            add("hermes_fleet_anchor", 1, {"node": anchor})
        keep = (placement.get("anchor") or {}).get("keep_always_on") or []
        if keep:
            lines.append("# HELP hermes_fleet_keep_always_on Nodes declared keep-always-on")
            lines.append("# TYPE hermes_fleet_keep_always_on gauge")
            for node in keep:
                add("hermes_fleet_keep_always_on", 1, {"node": node})

    if isinstance(power, dict) and power.get("nodes"):
        lines.append("# HELP hermes_power_class_info Declared power class for a node")
        lines.append("# TYPE hermes_power_class_info gauge")
        for node, entry in sorted((power.get("nodes") or {}).items()):
            if isinstance(entry, dict) and entry.get("power_class"):
                add(
                    "hermes_power_class_info",
                    1,
                    {"node": node, "class": entry["power_class"]},
                )
        lines.append("# HELP hermes_keep_always_on Power policy keep-always-on flag")
        lines.append("# TYPE hermes_keep_always_on gauge")
        for node, entry in sorted((power.get("nodes") or {}).items()):
            if isinstance(entry, dict):
                add("hermes_keep_always_on", 1 if entry.get("keep_always_on") else 0, {"node": node})

    lines.append("# HELP hermes_metrics_fresh 1 when the node telemetry is fresh")
    lines.append("# TYPE hermes_metrics_fresh gauge")
    for node in sorted(nodes):
        add("hermes_metrics_fresh", 1 if nodes[node]["fresh"] else 0, {"node": node})

    field_metrics = (
        ("hermes_workers", "hermes_workers"),
        ("hermes_fleet_cap", "fleet_cap"),
        ("hermes_units_1h", "units_1h"),
        ("hermes_spend_1h", "spend_1h"),
        ("hermes_cost_per_unit", "cost_per_unit"),
        ("hermes_waste_ratio", "waste_ratio"),
        ("hermes_swap_used_mb", "swap_used_mb"),
        ("hermes_load1_per_cpu", "load1_per_cpu"),
        ("hermes_mem_available_mb", "mem_available_mb"),
        ("hermes_disk_free_gb", "disk_free_gb"),
        ("hermes_headroom_score", "headroom_score"),
    )
    for metric, _field in field_metrics:
        lines.append(f"# TYPE {metric} gauge")
    lines.append("# TYPE hermes_worker_utilization gauge")
    lines.append("# TYPE hermes_storage_ok gauge")
    lines.append("# TYPE hermes_swap_thrash gauge")
    lines.append("# TYPE hermes_swap_in_mb_s gauge")
    lines.append("# TYPE hermes_swap_out_mb_s gauge")
    lines.append("# TYPE hermes_waste_ratio_high gauge")
    lines.append("# TYPE hermes_gateway_active gauge")
    lines.append("# TYPE hermes_scheduler_active gauge")

    for node in sorted(nodes):
        rec = nodes[node].get("record") or {}
        labels = {"node": node}
        for metric, field in field_metrics:
            value = rec.get(field)
            if field == "fleet_cap" and value is None:
                value = rec.get("static_cap_effective") or rec.get("max_workers")
            add(metric, value, labels)
        workers = _num(rec.get("hermes_workers"))
        cap = _num(rec.get("fleet_cap") or rec.get("static_cap_effective") or rec.get("max_workers"))
        if workers is not None and cap is not None and cap > 0:
            add("hermes_worker_utilization", workers / cap, labels)
        if "storage_ok" in rec:
            add("hermes_storage_ok", 1 if rec.get("storage_ok") else 0, labels)
        swap = rec.get("swap_thrash")
        if isinstance(swap, dict):
            if "thrashing" in swap:
                add("hermes_swap_thrash", 1 if swap.get("thrashing") else 0, labels)
            add("hermes_swap_in_mb_s", swap.get("in_mb_s"), labels)
            add("hermes_swap_out_mb_s", swap.get("out_mb_s"), labels)
        waste = _num(rec.get("waste_ratio"))
        if waste is not None:
            add("hermes_waste_ratio_high", 1 if waste >= 1.5 else 0, labels)
        gateway = _component_active(rec, ("gateway",))
        if gateway is not None:
            add("hermes_gateway_active", 1 if gateway else 0, labels)
        scheduler = _component_active(rec, ("scheduler", "workers"))
        if scheduler is not None:
            add("hermes_scheduler_active", 1 if scheduler else 0, labels)

    if snapshot.get("probe_services"):
        for metric, unit in (
            ("hermes_gateway_active", "hermes-gateway.service"),
            ("hermes_scheduler_active", "fleet-scheduler.service"),
        ):
            state = _systemd_active(unit)
            if state is not None:
                add(metric, 1 if state else 0, {"node": local_node})

    # State health: local marker/bleed state is always meaningful (absence of a
    # marker means not frozen/quarantined), so emit it for the local node.
    lines.append("# HELP hermes_frozen 1 when dispatch is frozen")
    lines.append("# TYPE hermes_frozen gauge")
    lines.append("# HELP hermes_quarantined 1 when the node is quarantined")
    lines.append("# TYPE hermes_quarantined gauge")
    lines.append("# HELP hermes_storm_cycles Number of storm cycles in bleed state")
    lines.append("# TYPE hermes_storm_cycles gauge")
    local_state = snapshot.get("local_state") or {}
    add("hermes_frozen", 1 if local_state.get("frozen") else 0, {"node": local_node})
    add("hermes_quarantined", 1 if local_state.get("quarantined") else 0, {"node": local_node})
    add("hermes_storm_cycles", local_state.get("storm_cycles") or 0, {"node": local_node})
    for node, rec in sorted(nodes.items()):
        record = rec.get("record") or {}
        if node == local_node:
            continue
        if "frozen" in record:
            add("hermes_frozen", 1 if record.get("frozen") else 0, {"node": node})
        if "quarantined" in record:
            add("hermes_quarantined", 1 if record.get("quarantined") else 0, {"node": node})

    interventions = snapshot.get("interventions")
    if interventions is not None:
        for cat in CATEGORY_KEYS:
            lines.append(
                f"# TYPE hermes_{cat}_interventions_1h gauge"
            )
        for node, cats in sorted(interventions.items()):
            add("hermes_reaper_interventions_1h", cats.get("reaper", 0), {"node": node})
            add("hermes_resync_interventions_1h", cats.get("resync", 0), {"node": node})
            add("hermes_deadman_interventions_1h", cats.get("deadman", 0), {"node": node})

    digest_age = snapshot.get("digest_age_s")
    if digest_age is not None:
        lines.append("# HELP hermes_fleet_digest_age_s Seconds since the fleet digest was written")
        lines.append("# TYPE hermes_fleet_digest_age_s gauge")
        add("hermes_fleet_digest_age_s", digest_age, {"node": local_node})

    if snapshot.get("queue_age_s") is not None:
        lines.append("# HELP hermes_queue_state_age_s Seconds since local fleet_queue_state.json changed")
        lines.append("# TYPE hermes_queue_state_age_s gauge")
        lines.append("# HELP hermes_queue_state_stale 1 when queue state is older than threshold")
        lines.append("# TYPE hermes_queue_state_stale gauge")
        add("hermes_queue_state_age_s", snapshot.get("queue_age_s"), {"node": local_node})
        add(
            "hermes_queue_state_stale",
            1 if snapshot.get("queue_stale") else 0,
            {"node": local_node},
        )
        if snapshot.get("queue_size") is not None:
            lines.append("# HELP hermes_queue_size Local queue task count from fleet_queue_state.json")
            lines.append("# TYPE hermes_queue_size gauge")
            add("hermes_queue_size", snapshot.get("queue_size"), {"node": local_node})

    coordinator = snapshot.get("coordinator")
    if isinstance(coordinator, dict):
        lines.append("# HELP hermes_fleet_coordinator_ok 1 when coordinator status was read")
        lines.append("# TYPE hermes_fleet_coordinator_ok gauge")
        ok = "_error" not in coordinator
        add("hermes_fleet_coordinator_ok", 1 if ok else 0)
        if ok:
            leases = coordinator.get("leases") if isinstance(coordinator.get("leases"), list) else []
            active = [
                lease for lease in leases
                if isinstance(lease, dict)
                and str(lease.get("status", "active")) == "active"
            ]
            by_node: dict[str, int] = {}
            tasks_by_node: dict[str, int] = {}
            for lease in active:
                node = str(lease.get("node") or "unknown")
                by_node[node] = by_node.get(node, 0) + 1
                task_ids = lease.get("task_ids")
                if isinstance(task_ids, list):
                    tasks_by_node[node] = tasks_by_node.get(node, 0) + len(task_ids)
                else:
                    tasks_by_node[node] = tasks_by_node.get(node, 0) + int(
                        _num(lease.get("tasks")) or 0
                    )
            lines.append("# HELP hermes_leases_active Active coordinator leases")
            lines.append("# TYPE hermes_leases_active gauge")
            add("hermes_leases_active", len(active))
            lines.append("# HELP hermes_leases_by_node Active leases per node")
            lines.append("# TYPE hermes_leases_by_node gauge")
            lines.append("# HELP hermes_running_tasks Tasks covered by active leases per node")
            lines.append("# TYPE hermes_running_tasks gauge")
            # Emit an explicit zero for every known/coordinator node so an idle
            # cluster is visible as 0 instead of "No data" on the dashboard.
            node_names = set(by_node) | set(tasks_by_node) | set(known)
            for entry in coordinator.get("nodes") or []:
                if isinstance(entry, dict):
                    name = entry.get("name") or entry.get("node")
                    if name:
                        node_names.add(str(name))
            for node in sorted(node_names):
                add("hermes_leases_by_node", by_node.get(node, 0), {"node": node})
                add("hermes_running_tasks", tasks_by_node.get(node, 0), {"node": node})

    return lines


def render_text(snapshot: dict[str, Any]) -> str:
    body = render_metrics(snapshot)
    return "\n".join(body) + "\n"


class _Handler(BaseHTTPRequestHandler):
    server_version = "hermes-fleet-exporter"

    def do_GET(self):  # noqa: N802
        if self.path.split("?", 1)[0] not in ("/metrics", "/healthz"):
            self.send_response(404)
            self.end_headers()
            return
        try:
            snapshot = self.server.snapshot_fn()  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            self.send_response(500)
            self.end_headers()
            self.wfile.write(f"collector error: {exc}\n".encode())
            return
        if self.path.split("?", 1)[0] == "/metrics":
            payload = render_text(snapshot).encode("utf-8")
            ctype = "text/plain; version=0.0.4; charset=utf-8"
        else:
            payload = json.dumps(
                {
                    "ok": True,
                    "nodes": len(snapshot.get("nodes") or {}),
                    "fresh": sum(
                        1 for n in (snapshot.get("nodes") or {}).values() if n.get("fresh")
                    ),
                    "up": 1,
                },
                sort_keys=True,
            ).encode("utf-8")
            ctype = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # noqa: A003
        return


def serve(bind: str, port: int, snapshot_fn) -> None:
    httpd = ThreadingHTTPServer((bind, port), _Handler)
    httpd.snapshot_fn = snapshot_fn  # type: ignore[attr-defined]
    print(f"hermes-fleet-exporter listening on {bind}:{port}", file=sys.stderr)
    httpd.serve_forever()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bot-dir", default=os.environ.get("HERMES_BOT_DIR", os.path.expanduser("~/.hermes/bot")))
    ap.add_argument("--placement", default=None)
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--bind", default=os.environ.get("HERMES_FLEET_EXPORTER_BIND", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--fresh-after", type=float, default=DEFAULT_FRESH_AFTER_S)
    ap.add_argument("--queue-stale-after", type=float, default=DEFAULT_QUEUE_STALE_S)
    ap.add_argument("--intervention-window", type=float, default=DEFAULT_INTERVENTION_WINDOW_S)
    ap.add_argument("--probe-services", action="store_true")
    ap.add_argument("--coordinator-file", default=None)
    ap.add_argument("--coordinator-url", default=None)
    args = ap.parse_args(argv)

    def snapshot() -> dict[str, Any]:
        return collect_snapshot(
            args.bot_dir,
            placement_path=args.placement,
            fresh_after_s=args.fresh_after,
            queue_stale_s=args.queue_stale_after,
            intervention_window_s=args.intervention_window,
            probe_services=args.probe_services,
            coordinator_file=args.coordinator_file,
            coordinator_url=args.coordinator_url,
        )

    if args.serve:
        serve(args.bind, args.port, snapshot)
        return 0
    snap = snapshot()
    if args.json:
        print(json.dumps(snap, indent=2, sort_keys=True, default=str))
    else:
        print(render_text(snap), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
