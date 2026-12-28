#!/usr/bin/env python3
"""RED-first contract: no fleet host relies on the controller-home env lookup
for its paths while pointing ``home_dir`` at a DIFFERENT user's home.

`inventory.ini` `[all:vars]` derives `hermes_home`/`bot_dir`/`scripts_dir`/
`hermes_bin` from ``lookup('env','HOME')`` — the *controller's* home. A host
that overrides ``home_dir`` to another user's home (e.g. `node-a` →
``/home/fleet`` while the controller is ``/home/fleet``) must therefore
declare those paths EXPLICITLY, or a converge from a foreign controller writes
to ``/home/<controller>/.hermes/bot`` on the target and fails with
`[Errno 13] Permission denied`.

Proven: REPORT-t_swapchurn-guard.md §7.2 — "node-a is the only host that
relies on the env-lookup defaults" and a live-router converge from node-f failed
with `dest '/home/fleet/.hermes/bot/src/' must be an existing dir`.

The failing-before behaviour: node-a had `home_dir=/home/fleet` but no
explicit `bot_dir`/`scripts_dir`/`hermes_home`.
"""
from __future__ import annotations

import re
from pathlib import Path

INVENTORY = Path(__file__).resolve().parent.parent / "inventory.ini"

# Paths that `[all:vars]` derives from the controller's HOME env lookup.
DERIVED = ("hermes_home", "bot_dir", "scripts_dir", "hermes_bin")

# Hosts that ALSO override home_dir to a foreign user's home but have NOT yet
# been given explicit derived paths. Fixing them is out of scope for the
# live-router change; tracked so the guard does not go quietly green on a real
# latent bug (the same class that broke the node-a converge). Remove a host
# here once its inventory line declares all DERIVED paths.
KNOWN_UNFIXED_FOREIGN_HOME = {
    "node-b": "/home/fleet",  # converged from its own controller today
    "t14": "/home/fleet",   # likely a typo; no /home/fleet on the fleet
}


def _host_lines() -> list[str]:
    lines = []
    for raw in INVENTORY.read_text().splitlines():
        s = raw.strip()
        if not s or s.startswith(("#", "[")):
            continue
        if "ansible_host=" in s:
            lines.append(s)
    return lines


def _kv(line: str, key: str) -> str | None:
    m = re.search(rf"(?:^|\s){re.escape(key)}=(\S+)", line)
    return m.group(1) if m else None


def test_hosts_with_foreign_home_declare_explicit_paths():
    offenders = []
    for line in _host_lines():
        host = line.split()[0]
        home_dir = _kv(line, "home_dir")
        if home_dir is None:
            # Uses the [all:vars] default home_dir (controller HOME): the
            # derived paths point at the same (controller) home — consistent.
            continue
        if host in KNOWN_UNFIXED_FOREIGN_HOME:
            continue
        # A host that overrides home_dir must declare every derived path
        # explicitly, so a foreign controller cannot mis-resolve them.
        missing = [k for k in DERIVED if _kv(line, k) is None]
        if missing:
            offenders.append((host, home_dir, missing))
    assert not offenders, (
        "hosts overriding home_dir without explicit derived paths "
        "(foreign-controller converge will write to the wrong home): "
        f"{offenders}")


def test_known_unfixed_foreign_home_hosts_are_real():
    """If one of the known-gap hosts gains explicit paths, promote it out of
    KNOWN_UNFIXED_FOREIGN_HOME (so the guard covers it)."""
    by_host = {x.split()[0]: x for x in _host_lines()}
    for host in KNOWN_UNFIXED_FOREIGN_HOME:
        line = by_host.get(host)
        assert line is not None, f"{host} left the inventory; drop it from the set"
        declared = [k for k in DERIVED if _kv(line, k) is not None]
        assert not declared, (
            f"{host} now declares {declared}; remove it from "
            "KNOWN_UNFIXED_FOREIGN_HOME so the guard covers it")


def test_node-a_declares_fleet_paths():
    line = next((x for x in _host_lines() if x.split()[0] == "node-a"), None)
    assert line is not None, "node-a host line missing"
    assert _kv(line, "bot_dir") == "/home/fleet/.hermes/bot", line
    assert _kv(line, "scripts_dir") == "/home/fleet/.hermes/scripts", line
    assert _kv(line, "hermes_home") == "/home/fleet/.hermes", line


if __name__ == "__main__":
    test_hosts_with_foreign_home_declare_explicit_paths()
    test_known_unfixed_foreign_home_hosts_are_real()
    test_node-a_declares_fleet_paths()
    print("inventory foreign-home paths: OK")
