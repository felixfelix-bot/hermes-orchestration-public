#!/usr/bin/env python3
"""fleet_lan_inventory.py — find Hermes nodes on the current L2 network.

The normal inventory targets roaming laptops by `<node>.fips`, which does not
resolve while the FIPS mesh is down.  During a gateway incident the operator
connects the controller to the dead gateway's LAN; this helper discovers the
nodes there and writes an Ansible inventory override:

    python3 scripts/fleet/fleet_lan_inventory.py --write /tmp/fleet-lan.ini
    ansible-playbook -i inventory.ini -i /tmp/fleet-lan.ini ...

It tries, in order:
  1. `<node>.fips` and `<node>.local` / `node-a.local` via getent,
  2. a parallel TCP:22 scan of the controller's local /24s,
then SSHes with the inventory's user/key pairs and maps `hostname` to the
fleet roster.

No secrets are read or written.  The generated file contains addresses, users
and key paths only; it is intended for /tmp or an ignored state/local dir.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import shlex
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

DEFAULT_KNOWN_HOSTS = "/tmp/fleet-known-hosts"

KNOWN_ALIASES = {
    "node-a": "node-a",
    "node-a": "node-a",
    "fleet-node-b": "node-b",
    "node-b": "node-b",
    "node-f": "node-f",
    "node-e": "node-e",
    "node-g": "node-g",
    "hermes": "node-c",
    "node-d": "node-d",
}


def log(*parts) -> None:
    print(*parts, file=sys.stderr, flush=True)


def expand(path: str) -> str:
    return os.path.expanduser(os.path.expandvars(path))


def parse_inventory(path: Path) -> dict[str, dict[str, str]]:
    """Return {host: {ansible_host/user/key}} from the repo inventory.

    Handles the repo's two shapes: bare members in [hermes] and the same host
    carrying vars on its [fleet] line.  Deliberately small; no Ansible import.
    """
    hosts: dict[str, dict[str, str]] = {}
    members: set[str] = set()
    section = ""
    for raw in path.read_text(errors="replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            continue
        if section not in ("hermes", "fleet"):
            continue
        try:
            parts = shlex.split(line)
        except ValueError:
            continue
        if not parts:
            continue
        name = parts[0]
        vals = {}
        for part in parts[1:]:
            if "=" in part:
                k, v = part.split("=", 1)
                vals[k] = v
        if section == "hermes":
            members.add(name)
        if vals:
            hosts.setdefault(name, {}).update(vals)
    return {n: hosts.get(n, {}) for n in sorted(members)}


def local_networks() -> list[ipaddress.IPv4Network]:
    try:
        raw = subprocess.run(["ip", "-j", "-4", "addr", "show"],
                             capture_output=True, text=True, timeout=10).stdout
        devs = json.loads(raw or "[]")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for dev in devs:
        name = dev.get("ifname", "")
        if name == "lo" or name.startswith(("fips", "docker", "br-", "veth",
                                            "virbr", "dummy", "tun", "wt0")):
            continue
        for ai in dev.get("addr_info", []):
            if ai.get("family") != "inet" or ai.get("scope") != "global":
                continue
            try:
                iface = ipaddress.ip_interface(f"{ai['local']}/{ai['prefixlen']}")
                net = iface.network
            except ValueError:
                continue
            # A /24 is the practical rescue case; skip huge scans.
            if net.prefixlen < 24 or net.prefixlen > 30:
                continue
            out.append(net)
    return sorted(set(out), key=str)


def candidate_ips(nets: list[ipaddress.IPv4Network]) -> list[str]:
    ips = []
    for net in nets:
        for host in net.hosts():
            ips.append(str(host))
    return ips


def tcp_open(ip: str, port: int = 22, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def ensure_known_hosts(path: str) -> str:
    """Create the dedicated rescue known_hosts with 0600 permissions."""
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch(exist_ok=True)
    os.chmod(p, 0o600)
    return str(p)


def ssh_hostname(ip: str, user: str, key: str | None, known_hosts: str,
                 timeout: int = 4) -> str | None:
    argv = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"UserKnownHostsFile={ensure_known_hosts(known_hosts)}",
            "-o", "LogLevel=ERROR"]
    if key:
        argv += ["-i", key]
    argv += [f"{user}@{ip}", "hostname"]
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           timeout=timeout + 4)
    except Exception:  # noqa: BLE001
        return None
    if r.returncode != 0:
        return None
    return (r.stdout or "").strip().splitlines()[0].strip() if r.stdout.strip() else None


def key_for(meta: dict[str, str]) -> str | None:
    """An inventory key that exists on this controller, else the operator key."""
    raw = meta.get("ansible_ssh_private_key_file")
    if raw:
        key = expand(raw)
        if Path(key).is_file():
            return key
    fallback = expand("~/.ssh/id_ed25519")
    return fallback if Path(fallback).is_file() else None


def map_node(hostname: str | None) -> str | None:
    if not hostname:
        return None
    h = hostname.lower().split(".")[0].strip()
    if h in KNOWN_ALIASES:
        return KNOWN_ALIASES[h]
    for prefix, node in KNOWN_ALIASES.items():
        if h.startswith(prefix):
            return node
    return None


def resolve_mdns(node: str) -> str | None:
    names = [f"{node}.fips"]
    if node == "node-a":
        names.append("node-a.local")
    names.append(f"{node}.local")
    for name in names:
        try:
            r = subprocess.run(["getent", "hosts", name], capture_output=True,
                               text=True, timeout=4)
        except Exception:  # noqa: BLE001
            continue
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] not in ("localhost",):
                return parts[0]
    return None


def discover(inventory: Path, nets: list[ipaddress.IPv4Network],
             workers: int, mdns_only: bool,
             known_hosts: str) -> dict[str, dict[str, str]]:
    inv = parse_inventory(inventory)
    found: dict[str, dict[str, str]] = {}

    # 1. mDNS / FIPS names
    for node in inv:
        addr = resolve_mdns(node)
        if not addr:
            continue
        meta = inv[node]
        user = meta.get("ansible_user") or os.environ.get("USER") or "root"
        key = key_for(meta)
        hn = ssh_hostname(addr, user, key, known_hosts)
        if not hn:
            log(f"mDNS/FIPS  {node:12} {addr:40} resolved but SSH failed; skipping")
            continue
        mapped = map_node(hn) or node
        found[mapped] = {"ansible_host": addr, "ansible_user": user,
                         "key": key or ""}
        log(f"mDNS/FIPS  {mapped:12} {addr:40} user={user}")
    if mdns_only:
        return found

    # 2. scan local subnets
    ips = candidate_ips(nets)
    log(f"scanning {len(ips)} addresses on {', '.join(str(n) for n in nets)} ...")
    open_ips: list[str] = []
    with ThreadPoolExecutor(max_workers=max(8, workers)) as pool:
        futs = {pool.submit(tcp_open, ip, 22, 0.8): ip for ip in ips}
        for fut in as_completed(futs):
            ip = futs[fut]
            try:
                if fut.result():
                    open_ips.append(ip)
            except Exception:  # noqa: BLE001
                pass
    log(f"{len(open_ips)} host(s) with SSH open")

    # Build (user, key) pairs from the inventory, de-duplicated.
    pairs: list[tuple[str, str | None]] = []
    for meta in inv.values():
        user = meta.get("ansible_user") or os.environ.get("USER") or "root"
        key = key_for(meta)
        if (user, key) not in pairs:
            pairs.append((user, key))
    fallback_key = expand("~/.ssh/id_ed25519")
    if Path(fallback_key).is_file() and (os.environ.get("USER") or "root", fallback_key) not in pairs:
        pairs.append((os.environ.get("USER") or "root", fallback_key))

    remaining = [n for n in inv if n not in found]
    for ip in open_ips:
        if not remaining:
            break
        for user, key in pairs:
            hn = ssh_hostname(ip, user, key, known_hosts)
            node = map_node(hn)
            if not node or node in found:
                continue
            found[node] = {"ansible_host": ip, "ansible_user": user,
                           "key": key or ""}
            log(f"LAN        {node:12} {ip:40} user={user} hostname={hn}")
            remaining.remove(node)
            break
    for node in remaining:
        log(f"MISSING    {node}")
    return found


def write_inventory(path: Path, found: dict[str, dict[str, str]],
                    known_hosts: str) -> None:
    common = (f"-o StrictHostKeyChecking=accept-new "
              f"-o UserKnownHostsFile={ensure_known_hosts(known_hosts)} "
              f"-o ConnectTimeout=10")
    lines = [
        "# Generated by scripts/fleet/fleet_lan_inventory.py",
        "# Temporary rescue inventory override (LAN/FIPS addresses).",
        "[hermes]",
    ]
    for node in sorted(found):
        meta = found[node]
        line = f"{node} ansible_host={meta['ansible_host']} ansible_user={meta['ansible_user']}"
        if meta.get("key"):
            line += f" ansible_ssh_private_key_file={meta['key']}"
        line += f" ansible_ssh_common_args={shlex.quote(common)}"
        lines.append(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    log(f"wrote {path} ({len(found)} host(s))")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inventory", default=str(Path(__file__).resolve().parents[2] / "inventory.ini"))
    ap.add_argument("--write", default="/tmp/fleet-lan.ini")
    ap.add_argument("--workers", type=int, default=64)
    ap.add_argument("--known-hosts", default=DEFAULT_KNOWN_HOSTS)
    ap.add_argument("--mdns-only", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    inv = Path(args.inventory)
    if not inv.is_file():
        log(f"inventory not found: {inv}")
        return 2
    nets = local_networks()
    if not nets and not args.mdns_only:
        log("no local IPv4 /24s found; try --mdns-only")
        return 2
    found = discover(inv, nets, args.workers, args.mdns_only, args.known_hosts)
    if args.json:
        print(json.dumps(found, indent=1, sort_keys=True))
    else:
        write_inventory(Path(args.write), found, args.known_hosts)
    return 0 if found else 1


if __name__ == "__main__":
    raise SystemExit(main())
