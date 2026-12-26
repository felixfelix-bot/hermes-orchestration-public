#!/usr/bin/env python3
"""Tests for the fail-fast follower router unit (WS1).

WS1's intent: a follower must fail fast when the leader is unreachable instead of
hanging a client thread. That used to be socat's `connect-timeout=3`.

The transport is no longer socat (audit 2026-12-04 C2: a raw byte relay cannot
carry the fleet token, so both hops became scripts/fleet/router_mesh_relay.py).
These tests therefore assert the INTENT — a short, explicit connect timeout on
the mesh hop — against whichever transport the units actually run, and keep the
socat assertions for any unit still using it.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELAY_MARKER = "router_mesh_relay.py"
FORWARD_UNIT_SOURCES = (
    ROOT / "systemd" / "router-forward.service",
    ROOT / "roles" / "16-router-mesh" / "tasks" / "main.yml",
    ROOT / "roles" / "17-root-active" / "tasks" / "main.yml",
)


def _exec_lines(text: str, needle: str) -> list[str]:
    return [line for line in text.splitlines()
            if line.strip().startswith("ExecStart=") and needle in line]


def test_follower_unit_fails_fast_when_leader_is_down():
    """router-forward.service must bound how long a dead leader can hang it."""
    text = (ROOT / "systemd" / "router-forward.service").read_text()
    relay = _exec_lines(text, RELAY_MARKER)
    socat = _exec_lines(text, "socat")
    assert relay or socat, "router-forward.service has no forwarding ExecStart"
    # Whichever transport is in use must carry a short, explicit connect timeout.
    assert "connect-timeout=3" in text or "ROUTER_RELAY_CONNECT_TIMEOUT_S" in text


def test_role16_follower_unit_fails_fast():
    text = (ROOT / "roles" / "16-router-mesh" / "tasks" / "main.yml").read_text()
    relay = _exec_lines(text, RELAY_MARKER + " --mode inject")
    socat = _exec_lines(text, "TCP-LISTEN")
    assert relay or socat, "role 16 has no follower forwarding ExecStart"
    if socat and not relay:
        assert all("connect-timeout=3" in line for line in socat)


def test_relay_connect_timeout_is_short():
    """The relay's own default carries WS1: a dead leader fails in seconds."""
    src = (ROOT / "scripts" / "fleet" / RELAY_MARKER).read_text()
    m = re.search(r'ROUTER_RELAY_CONNECT_TIMEOUT_S"\s*,\s*"([0-9.]+)"', src)
    assert m, "router_mesh_relay.py has no connect-timeout default"
    assert float(m.group(1)) <= 5.0, (
        f"connect timeout {m.group(1)}s is too long — a dead leader would hang "
        "the follower (WS1)")


def test_follower_forward_units_escape_systemd_percent_s():
    """A bare %s in systemd ExecStart expands to the user's shell, not printf.

    Regression (2026-12-15): node-a's inject relay launched with
    `--upstream /bin/bash` because `printf "%s"` became `printf "/bin/bash"`,
    returning 502 `router unreachable at /bin/bash:9099` for every T14 request.
    """
    for path in FORWARD_UNIT_SOURCES:
        text = path.read_text()
        execs = [
            line for line in text.splitlines()
            if "ExecStart=" in line
            and RELAY_MARKER in line
            and "--mode inject" in line
        ]
        assert execs, f"{path} has no inject relay ExecStart"
        for line in execs:
            assert not re.search(r"""printf\s+(["'])%s\1""", line), (
                f"{path}: unescaped %s is expanded by systemd to the user shell: {line}"
            )
            assert re.search(r"""printf\s+(["'])%%s\1""", line), (
                f"{path}: expected escaped printf %%s in: {line}"
            )
