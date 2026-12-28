#!/usr/bin/env python3
"""egress_dns_pin.py — pin systemd-resolved DNS to the winning default route.

A gateway change can move the default route to a link that has an address and a
route but no resolver. systemd-resolved then has no server for ordinary names
(only the FIPS ``~fips`` route owned by fips-dns.service), every provider
hostname fails at lookup, and the flat router reports "egress degraded" even
though raw-IP egress works (node-f, 2026-12-11).

This script derives the lowest-metric default route and applies:

    resolvectl dns <iface> <gateway> <extra...>
    resolvectl domain <iface> ~.
    resolvectl default-route <iface> yes
    resolvectl flush-caches            # only when the config changed

It reverts the previous link when the uplink moves and never touches the global
``~fips`` routing domain. It is a no-op when the link already has DNS and the
probe host resolves, so it does not fight a healthy DHCP/NetworkManager setup.

Config (default /etc/hermes/egress-dns.json)::

    {"dns": ["1.1.1.1"], "include_gateway": true,
     "probe_host": "api.deepseek.com",
     "state_file": "/run/hermes-egress-dns.iface"}

Usage: egress_dns_pin.py [--config PATH] [--dry-run] [--json] [--force]
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULTS = {
    "dns": ["1.1.1.1"],
    "include_gateway": True,
    "probe_host": "api.deepseek.com",
    "state_file": "/run/hermes-egress-dns.iface",
    "config_path": "/etc/hermes/egress-dns.json",
}

_LINK_RE = re.compile(r"^Link\s+\d+\s+\(([^)]+)\):\s*(.*)$")


def log(*parts: object) -> None:
    print("[egress-dns]", *parts, flush=True)


def _run(args: list[str], timeout: int = 15) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        return subprocess.CompletedProcess(args, 1, "", str(exc))


def load_config(path: str | None = None) -> dict:
    cfg = json.loads(json.dumps(DEFAULTS))
    target = Path(path or cfg["config_path"])
    try:
        cfg.update(json.loads(target.read_text()))
    except Exception:
        pass
    return cfg


def parse_default_route(rows: list[dict]) -> tuple[str, str] | None:
    """Return (iface, gateway) for the lowest-metric usable default route."""
    best: tuple[int, str, str] | None = None
    for row in rows or []:
        dev, via = row.get("dev"), row.get("gateway")
        if not dev or not via:
            continue
        try:
            metric = int(row.get("metric") or 0)
        except (TypeError, ValueError):
            metric = 0
        if best is None or metric < best[0]:
            best = (metric, dev, via)
    return (best[1], best[2]) if best else None


def parse_resolvectl_table(text: str) -> dict[str, list[str]]:
    """Parse ``resolvectl dns`` / ``resolvectl domain`` output by interface."""
    out: dict[str, list[str]] = {}
    for line in (text or "").splitlines():
        m = _LINK_RE.match(line.strip())
        if not m:
            continue
        out[m.group(1)] = m.group(2).split() if m.group(2).strip() else []
    return out


def desired_servers(gateway: str, cfg: dict) -> list[str]:
    """Gateway first (when enabled), then extras, de-duplicated and ordered."""
    servers: list[str] = []
    if cfg.get("include_gateway", True) and gateway:
        servers.append(gateway)
    for srv in cfg.get("dns") or []:
        if srv and srv not in servers:
            servers.append(srv)
    return servers


def needs_apply(current: list[str], domains: list[str], servers: list[str]) -> bool:
    """True when the link is not already pinned to this server set."""
    return sorted(current) != sorted(servers) or "~." not in domains


def preserved_domains(domains: list[str]) -> list[str]:
    """Existing search/routing domains to keep when adding the wildcard."""
    out: list[str] = []
    for d in domains or []:
        if d and d != "~." and d not in out:
            out.append(d)
    return out


def build_commands(iface: str, servers: list[str],
                   preserve: list[str] | None = None) -> list[list[str]]:
    return [
        ["resolvectl", "dns", iface, *servers],
        ["resolvectl", "domain", iface,
         *preserved_domains(preserve or []), "~."],
        ["resolvectl", "default-route", iface, "yes"],
        ["resolvectl", "flush-caches"],
    ]


def probe_ok(host: str) -> bool:
    """True when the system resolver can answer for ``host``."""
    if not host:
        return True
    if not shutil.which("getent"):
        return False
    r = _run(["getent", "hosts", host], timeout=8)
    return r.returncode == 0 and bool((r.stdout or "").strip())


def current_state(cmd: str) -> dict[str, list[str]]:
    r = _run(["resolvectl", cmd], timeout=10)
    return parse_resolvectl_table(r.stdout or "")


def read_previous(path: str) -> str:
    try:
        return Path(path).read_text().strip()
    except Exception:
        return ""


def write_previous(path: str, iface: str) -> None:
    try:
        Path(path).write_text(iface + "\n")
    except OSError:
        pass


def iface_exists(iface: str) -> bool:
    return _run(["ip", "link", "show", iface], timeout=8).returncode == 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="apply even when the probe host already resolves")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    route = parse_default_route(
        json.loads(_run(["ip", "-j", "route", "show", "default"]).stdout or "[]"))
    result: dict = {"changed": False, "commands": []}
    if route is None:
        result["reason"] = "no default route"
        print(json.dumps(result) if args.json else "[egress-dns] no default route")
        return 0

    iface, gateway = route
    servers = desired_servers(gateway, cfg)
    dns_now = current_state("dns").get(iface, [])
    dom_now = current_state("domain").get(iface, [])
    result.update({"iface": iface, "gateway": gateway, "servers": servers,
                   "current_dns": dns_now, "current_domains": dom_now})

    result["needs_apply"] = needs_apply(dns_now, dom_now, servers)
    # Repair-only: if names already resolve, do not touch a working setup.
    # This protects DHCP search domains and split-DNS nodes from normalization.
    if probe_ok(cfg["probe_host"]) and not args.force:
        result["reason"] = "already resolving"
        print(json.dumps(result) if args.json
              else f"[egress-dns] {iface} already resolving; leaving it alone")
        return 0

    previous = read_previous(cfg["state_file"])
    cmds: list[list[str]] = []
    if previous and previous != iface and iface_exists(previous):
        cmds.append(["resolvectl", "revert", previous])
    cmds.extend(build_commands(iface, servers, dom_now))
    result["commands"] = cmds

    if args.dry_run:
        result["reason"] = "dry-run"
        print(json.dumps(result, indent=1) if args.json
              else "\n".join(" ".join(c) for c in cmds))
        return 0

    for cmd in cmds:
        r = _run(cmd, timeout=20)
        if r.returncode != 0:
            log("failed:", " ".join(cmd), (r.stderr or "").strip()[:200])
            result["error"] = (r.stderr or "").strip()[:400]
            print(json.dumps(result) if args.json else "[egress-dns] failed")
            return 1

    write_previous(cfg["state_file"], iface)
    result["changed"] = True
    result["probe_ok"] = probe_ok(cfg["probe_host"])
    msg = (f"pinned {iface} -> {', '.join(servers)}; "
           f"{cfg['probe_host']} resolves={result['probe_ok']}")
    if args.json:
        print(json.dumps(result, indent=1))
    else:
        log(msg)
    return 0 if result["probe_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
