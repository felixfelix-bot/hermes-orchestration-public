#!/usr/bin/env python3
"""mptcp_uplink_select.py — opportunistic per-host MPTCP uplink selector.

Discovers physical uplinks (the same rule as egress_health.discover_interfaces),
probes each one per-interface with the egress_health probes (gateway ping,
1.1.1.1 ping, TLS handshake ms), folds in a small FIPS-mesh health tie-break
when fipsctl is present, chooses a diversity-first set of uplinks, and applies
only the MPTCP endpoints and source-specific routes for that set.

Fail-open: if discovery or probing fails, or no uplink is viable, the previously
applied endpoints/routes are left untouched and one state record is written.

The selector never changes default routes; it adds a dedicated routing table
and a source rule for each selected uplink to the MPTCP server only.

Usage:
    mptcp_uplink_select.py --once [--dry-run] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import egress_health as eh  # noqa: E402

DEFAULT_SERVER = "167.235.218.44"
DEFAULT_STATE = "/var/lib/hermes-mptcp-client/state.json"
DEFAULT_CONFIG = "/etc/hermes/mptcp-client/selector.json"
TABLE_BASE = 1200
PREF_BASE = 1200

DEFAULTS: dict[str, Any] = {
    "server": DEFAULT_SERVER,
    "max_subflows": 2,
    "min_ok_providers": 1,
    "allow_same_class": True,
    "backup_secondary": False,
    "providers": list(eh.DEFAULTS["providers"]),
    "tls_timeout_s": int(eh.DEFAULTS["tls_timeout_s"]),
    "ping_wait_s": int(eh.DEFAULTS["ping_wait_s"]),
    "exclude_prefixes": list(eh.DEFAULTS["exclude_prefixes"]),
    "state_path": DEFAULT_STATE,
}


def classify_iface(name: str) -> str:
    """Coarse physical class used for diversity selection."""
    if name.startswith("wl"):
        return "wifi"
    if name.startswith(("ww", "rmnet")):
        return "lte"
    if name.startswith(("en", "eth")):
        return "ethernet"
    return "other"


def iface_ipv4(iface: str) -> str:
    """Return the first global IPv4 address on `iface`, or ''."""
    r = eh._run(["ip", "-j", "-4", "addr", "show", "dev", iface])
    try:
        data = json.loads(r.stdout or "[]")
        for dev in data:
            for ai in dev.get("addr_info") or []:
                if ai.get("family") == "inet" and ai.get("scope") == "global":
                    return str(ai.get("local") or "")
    except (json.JSONDecodeError, AttributeError):
        pass
    return ""


def discover_candidates(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    excludes = cfg.get("exclude_prefixes") or eh.DEFAULTS["exclude_prefixes"]
    gateways = eh.gateways()
    out: list[dict[str, Any]] = []
    for iface in eh.discover_interfaces(excludes):
        ip = iface_ipv4(iface)
        if not ip:
            continue
        out.append({
            "iface": iface,
            "class": classify_iface(iface),
            "ip": ip,
            "gateway": gateways.get(iface, ""),
        })
    return out


def probe_candidate(cand: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    res = eh.probe_interface(
        cand["iface"],
        cand.get("gateway") or None,
        cfg.get("providers") or eh.DEFAULTS["providers"],
        int(cfg.get("tls_timeout_s", 8)),
        int(cfg.get("ping_wait_s", 2)),
    )
    res["score"] = eh.score(res)
    return res


def parse_ss_mptcp(raw: str) -> list[dict[str, Any]]:
    """Parse `ss -Mti` MPTCP/MPTCP-subflow rows into per-socket stats."""
    rows: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal cur
        if cur is None:
            return
        info = " ".join(cur["info"])
        if "tcp-ulp-mptcp" not in info and "token:" not in info:
            cur = None
            return
        row = cur["row"]
        row["mptcp"] = "tcp-ulp-mptcp" in info
        m = re.search(r"\brtt:([0-9.]+)/", info)
        row["rtt_ms"] = float(m.group(1)) if m else None
        m = re.search(r"\bbytes_sent:(\d+)", info)
        row["bytes_sent"] = int(m.group(1)) if m else 0
        m = re.search(r"\bbytes_received:(\d+)", info)
        row["bytes_received"] = int(m.group(1)) if m else 0
        m = re.search(r"\bdelivery_rate[:\s]+([0-9.]+)\s*([KkMmGg]?)bps", info)
        if m:
            factor = {"": 1, "k": 1000, "K": 1000, "m": 1000000, "M": 1000000,
                      "g": 1000000000, "G": 1000000000}[m.group(2)]
            row["delivery_rate_bps"] = int(float(m.group(1)) * factor)
        else:
            row["delivery_rate_bps"] = None
        m = re.search(r"\btoken:(\S+)", info)
        row["token"] = m.group(1) if m else ""
        rows.append(row)
        cur = None

    for line in (raw or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split()
        if len(parts) >= 6 and parts[0] in ("tcp", "tcp6", "mptcp", "mptcp6"):
            flush()
            token = parts[4]
            iface = ""
            if token.startswith("["):
                local, _, port = token.rpartition("]:")
                local = local.lstrip("[")
            else:
                local, _, port = token.rpartition(":")
            if "%" in local:
                local, iface = local.split("%", 1)
            try:
                lport = int(port)
            except ValueError:
                lport = 0
            cur = {
                "row": {"local_ip": local, "local_port": lport,
                        "iface": iface, "peer": parts[5]},
                "info": [],
            }
        elif cur is not None:
            cur["info"].append(stripped)
    flush()
    return rows


def ip_to_iface_4() -> dict[str, str]:
    r = eh._run(["ip", "-j", "-4", "addr", "show"])
    out: dict[str, str] = {}
    try:
        for dev in json.loads(r.stdout or "[]"):
            ifname = str(dev.get("ifname", ""))
            for ai in dev.get("addr_info") or []:
                if ai.get("family") == "inet" and ai.get("local") and ifname:
                    out[str(ai["local"])] = ifname
    except json.JSONDecodeError:
        pass
    return out


def read_subflow_stats(raw: str | None = None) -> dict[str, dict[str, Any]]:
    """Aggregate active `ss -Mti` subflow stats per local interface."""
    if raw is None:
        r = eh._run(["ss", "-Mti"])
        raw = r.stdout or ""
    rows = parse_ss_mptcp(raw)
    ipmap = ip_to_iface_4() if rows else {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        iface = row.get("iface") or ipmap.get(row.get("local_ip", ""), "")
        if not iface:
            continue
        st = out.setdefault(iface, {
            "bytes_sent": 0, "bytes_received": 0, "rtt_ms": None,
            "delivery_rate_bps": None, "subflows": 0,
        })
        st["bytes_sent"] += int(row.get("bytes_sent", 0))
        st["bytes_received"] += int(row.get("bytes_received", 0))
        st["subflows"] += 1
        rtt = row.get("rtt_ms")
        if rtt is not None:
            st["rtt_ms"] = rtt if st["rtt_ms"] is None else min(st["rtt_ms"], rtt)
        rate = row.get("delivery_rate_bps")
        if rate is not None:
            st["delivery_rate_bps"] = max(st["delivery_rate_bps"] or 0, rate)
    return out


def subflow_adjust(score: float, stats: dict[str, Any] | None) -> float:
    """Small tie-break from live `ss -Mti` subflow stats; idle links unchanged."""
    if not stats:
        return score
    sent = int(stats.get("bytes_sent", 0) or 0)
    recv = int(stats.get("bytes_received", 0) or 0)
    if sent + recv <= 0:
        return score
    rtt = stats.get("rtt_ms")
    if rtt is None:
        return score + 10.0
    if rtt <= 100:
        return score + 20.0
    if rtt <= 250:
        return score + 10.0
    return score - 10.0


def fips_mesh_health(fipsctl: str = "fipsctl", runner: Callable | None = None) -> dict[str, Any] | None:
    """Secondary overlay-health signal; never a per-link quality measurement."""
    exe = fipsctl if os.path.isabs(fipsctl) else shutil.which(fipsctl)
    if not exe:
        return None
    runner = runner or subprocess.run
    try:
        r = runner([exe, "show", "peers"], capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    try:
        doc = json.loads(getattr(r, "stdout", "") or "{}")
    except json.JSONDecodeError:
        return None
    peers = doc.get("peers") or []
    if not peers:
        return None
    srtts: list[float] = []
    losses: list[float] = []
    for peer in peers:
        mmp = peer.get("mmp") or {}
        if isinstance(mmp.get("srtt_ms"), (int, float)):
            srtts.append(float(mmp["srtt_ms"]))
        if isinstance(mmp.get("loss_rate"), (int, float)):
            losses.append(float(mmp["loss_rate"]))
    avg_srtt = sum(srtts) / len(srtts) if srtts else None
    max_loss = max(losses) if losses else 0.0
    healthy = bool(peers) and max_loss < 0.1 and (avg_srtt is None or avg_srtt < 1000.0)
    return {"peers": len(peers), "avg_srtt_ms": avg_srtt,
            "max_loss": max_loss, "healthy": healthy}


def fips_adjust(score: float, fips: dict[str, Any] | None) -> float:
    if not fips or not fips.get("peers"):
        return score
    return score + (25.0 if fips.get("healthy") else -50.0)


def select_uplinks(results: list[dict[str, Any]], *, max_subflows: int = 2,
                   min_ok_providers: int = 1,
                   allow_same_class: bool = True) -> list[dict[str, Any]]:
    """Diversity-first selection: best per class, then same-class fill."""
    viable = [
        dict(r) for r in results
        if int(r.get("ok_providers", 0)) >= min_ok_providers
        and float(r.get("score", -1.0)) >= 0.0
    ]
    viable.sort(key=lambda r: (-float(r.get("score", -1.0)), str(r.get("iface", ""))))
    selected: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in viable:
        if len(selected) >= max_subflows:
            break
        cls = str(r.get("class") or classify_iface(str(r.get("iface", ""))))
        if cls not in seen:
            selected.append(r)
            seen.add(cls)
    if allow_same_class:
        for r in viable:
            if len(selected) >= max_subflows:
                break
            if r not in selected:
                selected.append(r)
    return selected


def route_plan(selected: list[dict[str, Any]], server_ip: str,
               previous: list[dict[str, Any]] | None = None,
               all_ifaces: list[str] | None = None
               ) -> tuple[list[list[str]], list[dict[str, Any]]]:
    """Plan source-specific routes/rules for selected uplinks only."""
    previous = list(previous or [])
    order = sorted({
        str(i) for i in (all_ifaces or [])
        if i
    } | {str(u.get("iface")) for u in selected if u.get("iface")}
      | {str(p.get("iface")) for p in previous if p.get("iface")})

    def slot(iface: str) -> tuple[int, int]:
        return TABLE_BASE + order.index(iface), PREF_BASE + order.index(iface)

    selected_ifaces = {str(u.get("iface")) for u in selected if u.get("iface")}
    commands: list[list[str]] = []

    for p in previous:
        iface = p.get("iface")
        if not iface:
            continue
        table, pref = slot(str(iface))
        changed = (str(iface) not in selected_ifaces
                   or p.get("table") != table or p.get("pref") != pref)
        if changed:
            if p.get("pref") is not None:
                commands.append(["ip", "rule", "del", "pref", str(p["pref"])])
            if p.get("table") is not None:
                commands.append(["ip", "route", "flush", "table", str(p["table"])])

    applied: list[dict[str, Any]] = []
    for u in selected:
        iface = u.get("iface")
        ip = u.get("ip")
        gw = u.get("gateway") or ""
        if not iface or not ip or not gw:
            continue
        table, pref = slot(str(iface))
        commands.append(["ip", "route", "replace", f"{server_ip}/32", "via", str(gw),
                         "dev", str(iface), "table", str(table)])
        commands.append(["ip", "rule", "del", "pref", str(pref)])
        commands.append(["ip", "rule", "add", "from", str(ip), "to", server_ip,
                         "lookup", str(table), "pref", str(pref)])
        applied.append({"iface": str(iface), "ip": str(ip), "gateway": str(gw),
                        "table": table, "pref": pref})
    return commands, applied


def read_mptcp_limits() -> tuple[int, int]:
    """Return (add_addr_accepted, subflows) from `ip mptcp limits show`."""
    r = eh._run(["ip", "mptcp", "limits", "show"])
    text = r.stdout or ""
    m = re.search(r"add_addr_accepted\s+(\d+)", text)
    add = int(m.group(1)) if m else 0
    m = re.search(r"subflows\s+(\d+)", text)
    sub = int(m.group(1)) if m else 0
    return add, sub


def endpoint_plan(selected: list[dict[str, Any]],
                  existing: list[dict[str, Any]] | None = None, *,
                  max_subflows: int = 2,
                  backup_secondary: bool = False,
                  owned: list[Any] | None = None,
                  limits: tuple[int, int] | None = None
                  ) -> tuple[list[list[str]], list[list[str]]]:
    existing = list(existing or [])
    owned_before = {
        (str(k[0]), str(k[1])) for k in (owned or [])
        if isinstance(k, (list, tuple)) and len(k) >= 2
    }
    existing_by_key = {
        (str(e.get("address") or e.get("addr") or ""), str(e.get("dev") or "")): e
        for e in existing
    }
    desired_keys: set[tuple[str, str]] = set()
    added_keys: set[tuple[str, str]] = set()
    commands: list[list[str]] = []
    for idx, u in enumerate(selected):
        iface = u.get("iface")
        ip = u.get("ip")
        if not iface or not ip:
            continue
        key = (str(ip), str(iface))
        desired_keys.add(key)
        if key in existing_by_key:
            continue
        cmd = ["ip", "mptcp", "endpoint", "add", str(ip), "dev", str(iface), "subflow"]
        if backup_secondary and idx > 0:
            cmd.append("backup")
        commands.append(cmd)
        added_keys.add(key)
    for key, e in existing_by_key.items():
        if key in desired_keys:
            continue
        # Only remove endpoints this selector previously created/adopted.
        # Pre-existing endpoints owned by other services (tun/fips/veth/...) stay.
        if key not in owned_before:
            continue
        if e.get("id") is not None:
            commands.append(["ip", "mptcp", "endpoint", "delete", "id", str(e["id"])])
        elif key[0]:
            commands.append(["ip", "mptcp", "endpoint", "delete", key[0]])
    cur_add, cur_sub = (int(limits[0]), int(limits[1])) if limits else (0, 0)
    want_sub = max(cur_sub, int(max_subflows))
    want_add = max(cur_add, int(max_subflows))
    if want_sub > cur_sub or want_add > cur_add:
        commands.append(["ip", "mptcp", "limits", "set", "subflow", str(want_sub),
                         "add_addr_accepted", str(want_add)])
    owned_after = [list(k) for k in sorted((owned_before & desired_keys) | added_keys)]
    return commands, owned_after


def read_existing_endpoints() -> list[dict[str, Any]]:
    r = eh._run(["ip", "-j", "mptcp", "endpoint", "show"])
    try:
        data = json.loads(r.stdout or "[]")
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []


def apply_command(cmd: list[str]) -> int:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    return r.returncode


def load_state_file(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_state_file(path: str | Path, state: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True, default=str))
    os.replace(tmp, p)


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    if path and Path(path).is_file():
        try:
            data = json.loads(Path(path).read_text())
        except (json.JSONDecodeError, OSError):
            data = {}
        if isinstance(data, dict):
            cfg.update(data)
    return cfg


def run_once(cfg: dict[str, Any], *, dry_run: bool = False,
             deps: dict[str, Callable] | None = None) -> dict[str, Any]:
    deps = deps or {}
    discover = deps.get("discover") or discover_candidates
    probe = deps.get("probe") or probe_candidate
    fips_fn = deps.get("fips") or fips_mesh_health
    subflow_fn = deps.get("subflow_stats") or read_subflow_stats
    limits_fn = deps.get("limits") or read_mptcp_limits
    run = deps.get("run") or apply_command
    read_eps = deps.get("read_endpoints") or read_existing_endpoints
    load_state = deps.get("load_state") or (lambda: load_state_file(
        cfg.get("state_path", DEFAULT_STATE)))
    save_state = deps.get("save_state") or (lambda s: save_state_file(
        cfg.get("state_path", DEFAULT_STATE), s))

    candidates = list(discover(cfg) or [])
    if not candidates:
        return {"ok": False, "reason": "no candidates", "dry_run": dry_run,
                "commands": [], "selected": [], "candidates": [], "fips": None,
                "errors": []}

    try:
        fips = fips_fn()
    except Exception:
        fips = None
    try:
        subflow = subflow_fn() or {}
    except Exception:
        subflow = {}
    try:
        limits = limits_fn() or (0, 0)
    except Exception:
        limits = (0, 0)

    probed: list[dict[str, Any]] = []
    errors: list[str] = []
    for cand in candidates:
        try:
            res = probe(cand, cfg) or {}
        except Exception as exc:  # noqa: BLE001 - fail open on probe error
            errors.append(f"{cand.get('iface')}: {exc}")
            res = {"ok_providers": 0, "score": -1.0}
        merged = dict(cand)
        merged.update(res)
        if "class" not in merged:
            merged["class"] = classify_iface(str(merged.get("iface", "")))
        base = float(merged.get("score", -1.0))
        merged["score"] = fips_adjust(base, fips)
        merged["subflow"] = subflow.get(str(merged.get("iface", "")), {})
        merged["score"] = subflow_adjust(merged["score"], merged["subflow"])
        probed.append(merged)

    selected = select_uplinks(
        probed,
        max_subflows=int(cfg.get("max_subflows", 2)),
        min_ok_providers=int(cfg.get("min_ok_providers", 1)),
        allow_same_class=bool(cfg.get("allow_same_class", True)),
    )
    if not selected:
        return {"ok": False, "reason": "no viable uplinks", "dry_run": dry_run,
                "commands": [], "selected": [], "candidates": probed,
                "fips": fips, "errors": errors}

    previous = load_state() or {}
    prev_routes = previous.get("routes", []) if isinstance(previous, dict) else []
    existing_eps = list(read_eps() or [])
    all_ifaces = (
        [str(c.get("iface")) for c in probed if c.get("iface")]
        + [str(u.get("iface")) for u in selected if u.get("iface")]
        + [str(p.get("iface")) for p in prev_routes if p.get("iface")]
    )
    route_cmds, applied = route_plan(
        selected, str(cfg.get("server", DEFAULT_SERVER)),
        previous=prev_routes, all_ifaces=all_ifaces)
    ep_cmds, owned_after = endpoint_plan(
        selected, existing_eps,
        max_subflows=int(cfg.get("max_subflows", 2)),
        backup_secondary=bool(cfg.get("backup_secondary", False)),
        owned=previous.get("endpoints", []) if isinstance(previous, dict) else [],
        limits=limits)
    commands = route_cmds + ep_cmds
    selected_ifaces = {str(u.get("iface")) for u in selected if u.get("iface")}
    ranking = []
    for r in sorted(probed, key=lambda x: (-float(x.get("score", -1.0)),
                                           str(x.get("iface", "")))):
        ranking.append({
            "iface": r.get("iface"), "class": r.get("class"),
            "score": r.get("score"), "ok_providers": r.get("ok_providers"),
            "median_tls_ms": r.get("median_tls_ms"),
            "selected": str(r.get("iface")) in selected_ifaces,
            "subflow": r.get("subflow", {}),
        })

    result = {
        "ok": True,
        "dry_run": bool(dry_run),
        "selected": selected,
        "candidates": probed,
        "ranking": ranking,
        "subflow": subflow,
        "fips": fips,
        "commands": commands,
        "routes": applied,
        "endpoints": owned_after,
        "errors": errors,
    }
    if dry_run:
        return result

    run_errors: list[str] = []
    for cmd in commands:
        try:
            rc = run(cmd)
            if isinstance(rc, int) and rc != 0 and "del" not in cmd:
                run_errors.append(f"{' '.join(cmd)} rc={rc}")
        except Exception as exc:  # noqa: BLE001
            run_errors.append(f"{' '.join(cmd)}: {exc}")
    if run_errors:
        result["ok"] = False
        result["errors"] = errors + run_errors
        return result

    save_state({
        "selected": [u.get("iface") for u in selected],
        "routes": applied,
        "endpoints": owned_after,
        "ranking": ranking,
        "subflow": subflow,
        "updated_at": int(time.time()),
        "fips": fips,
    })
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Opportunistic per-host MPTCP uplink selector")
    ap.add_argument("--once", action="store_true", help="discover, select and apply once")
    ap.add_argument("--dry-run", action="store_true", help="plan only; apply nothing")
    ap.add_argument("--json", action="store_true", help="emit JSON result")
    ap.add_argument("--config", default=os.environ.get("MPTCP_CLIENT_CONFIG", DEFAULT_CONFIG))
    ap.add_argument("--state", default=None)
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    if args.state:
        cfg["state_path"] = args.state
    if os.environ.get("MPTCP_CLIENT_SERVER"):
        cfg["server"] = os.environ["MPTCP_CLIENT_SERVER"]

    result = run_once(cfg, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True, default=str))
    else:
        print(json.dumps({
            "ok": result.get("ok"), "dry_run": result.get("dry_run"),
            "reason": result.get("reason", ""),
            "selected": [u.get("iface") for u in result.get("selected", [])],
            "commands": len(result.get("commands", [])),
            "errors": result.get("errors", []),
        }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
