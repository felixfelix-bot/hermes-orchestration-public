#!/usr/bin/env python3
"""Contract tests for role 89-router-peer-client + the peer FIPS dial target.

These pin the config-as-code contract for letting a NON-fleet FIPS peer (T14)
consume the fleet's token-authed market router share (role 83) over the private
mesh. They are offline: they assert the role/tunnel/inventory/playbook wiring,
not a live tunnel (the live read-back is recorded in
docs/PLAN-t14-opencode-router-peer.md — IaC gate 6).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "89-router-peer-client"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = (ROLE / "tasks" / "main.yml").read_text()
TUNNEL = (ROOT / "scripts" / "fleet" / "cw-router-tunnel.sh").read_text()
INV = (ROOT / "inventory.ini").read_text()
PLAYBOOK = (ROOT / "playbook-router-peer-open.yml").read_text()
PEER_CFG = (ROLE / "templates" / "opencode.json.j2").read_text()

# Fleet groups a peer must NEVER appear in (one-way trust: egress-only peer).
FORBIDDEN_GROUPS = ("hermes", "fleet", "opencode_nodes", "managers", "workers")


def _group_lines(text: str, name: str) -> list[str]:
    lines: list[str] = []
    current = None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("[") and s.endswith("]"):
            current = s[1:-1]
        elif current == name:
            lines.append(s)
    return lines


def _group_members(text: str, name: str) -> set[str]:
    return {line.split()[0] for line in _group_lines(text, name)}


def test_role_layout():
    for rel in ("defaults/main.yml", "tasks/main.yml", "README.md",
                "templates/opencode.json.j2"):
        assert (ROLE / rel).exists(), f"missing role file: {rel}"


def test_tunnel_supports_ordered_targets_and_stays_valid_bash():
    # Configurable, ordered dial list so a FIPS peer can dial node-a.fips
    # (no LAN / NetBird path to the router host).
    assert "CW_ROUTER_TARGETS" in TUNNEL, "tunnel must honour CW_ROUTER_TARGETS"
    assert "for host in" in TUNNEL, "dial must iterate the resolved target list"
    # The default (fleet) path must still be LAN -> NetBird.
    # The fallback env var follows the transport: the fleet runs on FIPS and has
    # no NetBird installed, so the second dial target is CW_ROUTER_FIPS. Both env
    # knobs must exist so an operator can override either leg.
    assert "CW_ROUTER_LAN" in TUNNEL and "CW_ROUTER_FIPS" in TUNNEL
    subprocess.run(
        ["bash", "-n", str(ROOT / "scripts" / "fleet" / "cw-router-tunnel.sh")],
        check=True,
    )


def test_defaults_contract():
    assert DEFAULTS["router_peer_enabled"] is False
    assert DEFAULTS["router_peer_local_port"] == 9099
    # Far end is the ACTIVE router's token-authed FIPS mesh relay (:9099),
    # never the dead node-a :9098 sidecar or the raw loopback proxy.
    assert DEFAULTS["router_peer_remote_port"] == 9099
    assert "router.json" in DEFAULTS["router_peer_active_router"]
    assert DEFAULTS["router_peer_router_host"].endswith(".fips")
    assert "router_token" in DEFAULTS["router_peer_share_token_remote"]
    assert "secrets" in DEFAULTS["router_peer_secret_dir"]
    assert "router_share.key" in DEFAULTS["router_peer_secret_file"]


def test_tasks_fetch_token_write_file_and_verify():
    # Token fetched over SSH (never in git / task output).
    assert "no_log: true" in TASKS
    assert "router_peer_share_token_remote" in TASKS
    # Secret delivered as the {file:} target.
    assert "router_peer_secret_file" in TASKS
    assert 'mode: "0600"' in TASKS
    # End-to-end verification present.
    assert "wait_for" in TASKS
    assert "/health" in TASKS
    assert "401" in TASKS  # unauthenticated chat must be rejected
    assert "/quota" in TASKS  # authenticated probe (token accepted)
    # The tunnel env must seed the ORDERED FIPS target list (the override the
    # tunnel script reads) — a model-list drift here silently breaks the FIPS peer.
    assert "CW_ROUTER_TARGETS={{ router_peer_router_hosts | join(' ') }}" in TASKS
    # The unit's ExecStart must resolve via hermes_home (not a hardcoded %h/.hermes).
    assert "ExecStart={{ hermes_home }}/scripts/cw-router-tunnel.sh" in TASKS


def test_peer_opencode_config_renders_valid_json():
    import json
    from jinja2 import Template
    out = Template(PEER_CFG).render(
        router_peer_secret_file="/home/x/.config/opencode/secrets/router_share.key")
    doc = json.loads(out)  # must be valid JSON after templating
    assert doc["provider"]["zaiproxy"]["options"]["apiKey"] == \
        "{file:/home/x/.config/opencode/secrets/router_share.key}"
    assert doc["provider"]["zaiproxy"]["options"]["baseURL"] == \
        "http://127.0.0.1:9099/"


def test_inventory_peer_group_is_egress_only():
    peers = _group_members(INV, "router_peers")
    assert "t14" in peers, "[router_peers] must contain t14"
    for group in FORBIDDEN_GROUPS:
        assert "t14" not in _group_members(INV, group), (
            f"t14 must not be a member of [{group}] (one-way trust)"
        )
    # The peer is run connection=local with the operator home.
    line = next(
        l for l in _group_lines(INV, "router_peers") if l.startswith("t14 ")
    )
    assert "ansible_connection=local" in line
    assert "router_peer_enabled=true" in line
    # No hardcoded router host: host, remote bind and SSH user all derive from
    # state/fleet/router.json's active pin (node-f.fips).
    assert "router_peer_router_host=" not in line


def test_playbook_targets_peer_group_only():
    assert "hosts: router_peers" in PLAYBOOK
    assert "89-router-peer-client" in PLAYBOOK


def test_peer_opencode_config_points_at_tunnel_with_file_secret():
    assert "127.0.0.1:9099" in PEER_CFG, "must use IPv4 loopback (IPv6 ghost trap)"
    assert "localhost:9099" not in PEER_CFG
    assert "{file:" in PEER_CFG, "share token must come from a {file:} ref"
    # The ref must be templated from router_peer_secret_file, never a hardcoded
    # home (an absolute /home/... breaks any peer whose home differs).
    assert "{file:{{ router_peer_secret_file }}}" in PEER_CFG
    assert "/home/" not in PEER_CFG, "no hardcoded home in the peer config"
    assert "zaiproxy" in PEER_CFG


def test_session_hygiene_guard_is_wired():
    """Long-lived -s resumes must be guarded (docs/SESSION-HYGIENE.md)."""
    assert DEFAULTS["router_peer_session_guard_max_age_days"] == 2
    assert "opencode_session_guard.py" in DEFAULTS["router_peer_session_guard_script"]
    assert DEFAULTS["router_peer_opencode_bin"].endswith(".opencode/bin/opencode")
    # The guard script is deployed and the shell function execs it.
    assert "opencode_session_guard.py" in TASKS
    assert "router_peer_session_guard_script" in TASKS
    assert "blockinfile" in TASKS, "shell wiring must be an idempotent managed block"
    assert "opencode() {" in TASKS, "must define an interactive opencode() wrapper"
    assert "router_peer_opencode_bin" in TASKS, "must exec the real binary by path"
