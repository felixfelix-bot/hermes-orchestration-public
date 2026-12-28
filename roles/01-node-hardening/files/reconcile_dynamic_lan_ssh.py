#!/usr/bin/env python3
"""Safely reconcile the one dynamic LAN SSH UFW rule.

This program deliberately has no knowledge of the FIPS firewall rule. It only
accepts a source subnet from an explicitly permitted physical interface and
owns the one command it writes to its state file. Observe mode is side-effect
free; enforcement is a separate, per-host opt-in.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_ALLOWED_INTERFACES = ("enp0s31f6",)


def emit(payload: dict[str, object], status: int) -> int:
    print(json.dumps(payload, sort_keys=True))
    return status


def candidate(address: str, interface: str, allowed_interfaces: tuple[str, ...], min_prefix: int, max_prefix: int) -> tuple[ipaddress.IPv4Network | None, str]:
    if interface not in allowed_interfaces:
        return None, "interface_not_allowed"
    try:
        iface = ipaddress.ip_interface(address)
    except ValueError:
        return None, "invalid_address"
    if not isinstance(iface, ipaddress.IPv4Interface):
        return None, "not_ipv4"
    if not iface.ip.is_private:
        return None, "non_private"
    if not min_prefix <= iface.network.prefixlen <= max_prefix:
        return None, "prefix_outside_policy"
    return iface.network, "valid_candidate"


def ufw(*args: str, dry_run: bool) -> None:
    if dry_run:
        return
    # The role does not set this. It exists solely for hermetic unit tests.
    binary = os.environ.get("HERMES_DYNAMIC_LAN_SSH_UFW", "/usr/sbin/ufw")
    subprocess.run([binary, *args], check=True, text=True)


def discover(allowed_interfaces: tuple[str, ...]) -> tuple[str | None, str | None]:
    """Return one active allowed IPv4 CIDR; never consider a tunnel or bridge."""
    for interface in allowed_interfaces:
        result = subprocess.run(
            ["/usr/sbin/ip", "-j", "-4", "addr", "show", "dev", interface, "scope", "global"],
            capture_output=True,
            check=False,
            text=True,
        )
        if result.returncode != 0:
            continue
        try:
            links = json.loads(result.stdout)
        except json.JSONDecodeError:
            continue
        for link in links:
            if link.get("operstate") != "UP":
                continue
            for info in link.get("addr_info", []):
                if info.get("family") == "inet" and info.get("scope") == "global":
                    return f'{info["local"]}/{info["prefixlen"]}', interface
    return None, None


def load_previous(state_file: Path) -> dict[str, str] | None:
    try:
        data = json.loads(state_file.read_text())
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"cannot read managed state: {error}") from error
    if not isinstance(data, dict) or set(data) != {"interface", "cidr"}:
        raise RuntimeError("managed state has an unexpected shape")
    return {"interface": str(data["interface"]), "cidr": str(data["cidr"])}


def exact_rule(interface: str, cidr: str, port: int) -> list[str]:
    return ["allow", "in", "on", interface, "from", cidr, "to", "any", "port", str(port), "proto", "tcp"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--address", help="CIDR assigned to the active interface")
    parser.add_argument("--interface")
    parser.add_argument("--discover", action="store_true", help="inspect allowed interfaces for a usable IPv4 address")
    parser.add_argument("--allowed-interface", action="append", default=[])
    parser.add_argument("--min-prefix", type=int, default=24)
    parser.add_argument("--max-prefix", type=int, default=24)
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--state-file", type=Path, default=Path("/var/lib/hermes/dynamic-lan-ssh/rule.json"))
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--observe", action="store_true")
    mode.add_argument("--enforce", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    allowed = tuple(args.allowed_interface) or DEFAULT_ALLOWED_INTERFACES
    if args.discover:
        args.address, args.interface = discover(allowed)
        if args.address is None or args.interface is None:
            return emit({"action": "refuse", "reason": "no_eligible_active_address"}, 2)
    if not args.address or not args.interface:
        parser.error("--address and --interface are required unless --discover is used")
    network, reason = candidate(args.address, args.interface, allowed, args.min_prefix, args.max_prefix)
    if network is None:
        return emit({"action": "refuse", "interface": args.interface, "reason": reason}, 2)

    cidr = str(network)
    base = {"candidate": cidr, "interface": args.interface, "reason": reason}
    if args.observe:
        return emit({"action": "observe", **base}, 0)

    rule = exact_rule(args.interface, cidr, args.port)
    if args.dry_run:
        return emit({"action": "would_apply", **base, "rule": rule}, 0)

    try:
        previous = load_previous(args.state_file)
        if previous and previous != {"interface": args.interface, "cidr": cidr}:
            # Delete only the exact rule that this service previously recorded.
            ufw("delete", *exact_rule(previous["interface"], previous["cidr"], args.port), dry_run=False)
        ufw(*rule, dry_run=False)
        args.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp = args.state_file.with_suffix(".tmp")
        temp.write_text(json.dumps({"interface": args.interface, "cidr": cidr}, sort_keys=True) + "\n")
        os.chmod(temp, 0o600)
        temp.replace(args.state_file)
    except (OSError, subprocess.CalledProcessError, RuntimeError) as error:
        return emit({"action": "failed", **base, "error": str(error)}, 1)
    return emit({"action": "applied", **base, "rule": rule}, 0)


if __name__ == "__main__":
    sys.exit(main())
