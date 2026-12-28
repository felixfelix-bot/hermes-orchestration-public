#!/usr/bin/env python3
"""The router share must be reachable over FIPS, not only over the legacy
NetBird overlay.

Why this exists
---------------
The fleet's transport is FIPS: every host resolves and dials `*.fips`, and
NetBird is no longer installed on node-f at all. But the router share on CW still
bound plain `AF_INET` / `0.0.0.0`, so `fips0` — an IPv6-only interface — could
not reach port 9098. Measured 2026-11-27 from node-b over FIPS:

    ping6  fd97:77d4:...:dee8   -> 0% loss, 2.19 ms
    :22    (sshd)               -> OK
    :9098  (lan-share-sidecar)  -> Connection refused

That refusal is the reason `inventory.ini` still carried three NetBird `198.51.100.x`
addresses: the fallback path could not be expressed in FIPS terms. It is a
socket-family choice, not an architecture decision.

These tests pin the two properties that make the migration safe:
  1. the sidecar has an IPv6 listener, so a FIPS peer can dial it;
  2. the tunnel's fallback default is a FIPS name, not an overlay IP, so a fleet
     with no NetBird installed still has a second dial target.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SIDECAR = ROOT / "scripts" / "fleet" / "lan-share-sidecar.py"
TUNNEL = ROOT / "scripts" / "fleet" / "cw-router-tunnel.sh"
INVENTORY = ROOT / "inventory.ini"


# ── 1. the listener must answer on IPv6 ─────────────────────────────────────

def test_sidecar_binds_dual_stack_not_ipv4_only():
    src = SIDECAR.read_text()
    # The old form was `address_family = socket.AF_INET`; AF_INET6 with
    # V6ONLY=0 accepts v4-mapped connections too, so one listener covers both
    # the LAN (v4/mDNS) and FIPS (v6) dial targets.
    assert "socket.AF_INET6" in src, (
        "lan-share-sidecar must listen on AF_INET6 so a FIPS peer (fips0 is "
        "IPv6-only) can reach 9098; plain AF_INET refuses v6 connections")
    assert not re.search(r"address_family\s*=\s*socket\.AF_INET\b(?!6)", src), (
        "plain AF_INET bind means fips0 cannot reach the share port")


def test_sidecar_clears_ipv6_only_so_the_lan_still_works():
    """Dual-stack is only dual if IPV6_V6ONLY is off; the default is platform
    dependent, so it must be set explicitly."""
    src = SIDECAR.read_text()
    assert "IPV6_V6ONLY" in src, (
        "AF_INET6 alone excludes IPv4 on some kernels; set IPV6_V6ONLY=0 so the "
        "existing LAN (mDNS/IPv4) dial target keeps working")


def test_sidecar_bind_default_is_a_v6_unspecified_address():
    src = SIDECAR.read_text()
    m = re.search(r'LAN_SHARE_BIND",\s*"([^"]+)"', src)
    assert m, "LAN_SHARE_BIND default not found"
    assert m.group(1) in ("::", "[::]"), (
        f"bind default {m.group(1)!r} is IPv4-only; with AF_INET6 it must be "
        "'::' (all interfaces, both families)")


# ── 2. the tunnel fallback must be expressible in FIPS terms ────────────────

def test_tunnel_has_no_netbird_default():
    src = TUNNEL.read_text()
    assert "198.51.100." not in src, (
        "the tunnel still defaults to a NetBird overlay address; the fleet has "
        "no NetBird transport, so that default can never answer")


def test_tunnel_fallback_default_is_a_fips_name():
    src = TUNNEL.read_text()
    m = re.search(r'FIPS="\$\{CW_ROUTER_FIPS:-([^}]+)\}"', src)
    assert m, "tunnel declares no FIPS fallback"
    assert m.group(1).endswith(".fips"), (
        f"FIPS fallback {m.group(1)!r} should be a *.fips mesh name so it "
        "follows the peer across address changes")


def test_tunnel_dial_order_is_lan_then_fips():
    src = TUNNEL.read_text()
    m = re.search(r"TARGETS=\((.*?)\)", src)
    assert m, "tunnel dial target list not found"
    order = m.group(1)
    assert "$LAN" in order and "$FIPS" in order
    assert order.index("$LAN") < order.index("$FIPS"), (
        "LAN must stay primary: the FIPS path costs a mesh hop and the LAN "
        "needs no overlay at all")


# ── 3. inventory must not advertise an overlay the fleet cannot use ─────────

def test_inventory_carries_no_netbird_addresses():
    text = INVENTORY.read_text()
    offenders = [ln for ln in text.splitlines() if "198.51.100." in ln]
    assert not offenders, (
        "inventory still carries NetBird 198.51.100.x addresses:\n  "
        + "\n  ".join(o.split()[0] for o in offenders))


def test_router_lan_client_fallback_is_fips_and_points_at_the_router():
    text = INVENTORY.read_text()
    m = re.search(r"router_lan_client_router_fips=fleet@(\S+)", text)
    assert m, ("inventory must set router_lan_client_router_fips for the node "
               "that uses the router share")
    assert m.group(1).endswith(".fips"), (
        f"router fallback {m.group(1)!r} must be a FIPS name, not an overlay IP")


def test_fleet_hosts_lists_carry_a_fips_address():
    """Dropping the overlay is only safe because a FIPS address is right there.

    `fleet_hosts` feeds role 13's peer `/etc/hosts` rendering and
    gen_passwords.py, so every entry list must still resolve without NetBird.
    """
    text = INVENTORY.read_text()
    lists = re.findall(r"fleet_hosts=(\S+)", text)
    assert lists, "no fleet_hosts entries found"
    for entry in lists:
        addrs = entry.split(",")
        assert any(a.endswith(".fips") or ":" in a or a.split(".")[0].isdigit()
                   for a in addrs), entry
        # the real assertion: something reachable without an overlay
        assert any("." in a and not a.startswith("198.51.100.") for a in addrs), (
            f"fleet_hosts {entry!r} would have no non-overlay address left")
