"""sshd forwarding policy must be explicit, and opt-out where tunnels are needed.

Measured 2026-12-09: `node-c`, `node-g` and `node-e` all ran
`allowtcpforwarding yes` while role 01 already shipped `X11Forwarding no` and
`AllowAgentForwarding no`. The audit report claimed forwarding was covered — it
was not: `AllowTcpForwarding` appears nowhere in the role.

Disabling it fleet-wide would be wrong. `systemd/signal-cli-tunnel.service` runs
`ssh -L [::1]:18081:...` and `roles/27-router-failover` installs
`cw-router-tunnel`, so SSH `-L` is a live production dependency. A blanket
`no` breaks the Signal bridge. The policy therefore has to be per-host.

These tests pin both halves: the directive exists, and it is driven by a
variable that defaults to allowing tunnels (so no tunnel host breaks silently).
"""
from __future__ import annotations

import re
from pathlib import Path

ROLE = Path(__file__).resolve().parents[1] / "roles" / "01-node-hardening"
TASKS = (ROLE / "tasks" / "main.yml").read_text()
DEFAULTS = (ROLE / "defaults" / "main.yml").read_text()


def test_allowtcpforwarding_is_pinned_in_the_sshd_dropin():
    assert "AllowTcpForwarding" in TASKS, (
        "sshd drop-in does not set AllowTcpForwarding, so the node inherits the "
        "sshd default (yes) and the role cannot express a tighter policy"
    )


def test_forwarding_value_is_variable_driven_not_hardcoded():
    line = next(
        (l for l in TASKS.splitlines() if "AllowTcpForwarding" in l), ""
    )
    assert "{{" in line, (
        f"AllowTcpForwarding must be variable-driven; a hardcoded value breaks "
        f"hosts that need ssh -L (signal-cli-tunnel, cw-router-tunnel). Got: {line!r}"
    )
    assert "hardening_ssh_allow_tcp_forwarding" in line


def test_the_default_keeps_tunnels_working():
    """Default must stay permissive: tunnel hosts exist and must not break."""
    m = re.search(r"^hardening_ssh_allow_tcp_forwarding:\s*(\S+)", DEFAULTS, re.M)
    assert m, "hardening_ssh_allow_tcp_forwarding missing from defaults"
    assert m.group(1).lower() in ("true", "yes"), (
        "defaulting to no would silently break signal-cli-tunnel and "
        "cw-router-tunnel on converge"
    )


def test_tunnel_using_hosts_are_documented_as_an_exception():
    """The reason the default is permissive must live in the role, not in chat."""
    assert "signal-cli-tunnel" in TASKS or "signal-cli-tunnel" in DEFAULTS, (
        "the role does not record WHICH consumers need ssh -L, so the next "
        "person will 'tighten' it and break the Signal bridge"
    )
