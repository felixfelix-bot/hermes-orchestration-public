"""Role/playbook wiring for public-edge canary + OpenCode fleet tooling."""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PE = ROOT / "roles/99-public-edge-canary"
OF = ROOT / "roles/99-opencode-fleet"


def test_public_edge_canary_role_wiring():
    defaults = yaml.safe_load((PE / "defaults/main.yml").read_text())
    assert "bond.orangesync.tech" in defaults["public_edge_canary_url"]
    tasks = (PE / "tasks/main.yml").read_text()
    assert "public_edge_canary.py" in tasks
    assert "hermes-public-edge-canary.service" in tasks
    assert "hermes-public-edge-canary.timer" in tasks
    assert "bond-dashboard" in tasks
    assert "hermes-bond-fallback-tunnel.service" in tasks
    assert "public_edge_canary_fallback_tunnel_proxy_args" in tasks
    assert "AddressFamily=any" in tasks
    assert "public_edge_canary_fallback_tunnel_proxy_jump" in defaults
    assert "launch locally" not in tasks
    assert "notify: Restart public edge relay" in tasks
    assert "notify: Restart public edge canary timer" in tasks
    assert "Reload user systemd (public edge canary)" in tasks
    handlers = yaml.safe_load((PE / "handlers/main.yml").read_text())
    names = [h["name"] for h in handlers]
    assert "Restart public edge relay" in names
    assert "Restart public edge canary timer" in names
    handler = next(h for h in handlers if h["name"] == "Restart public edge relay")
    assert handler["ansible.builtin.systemd"]["daemon_reload"] is True
    assert handler["ansible.builtin.systemd"]["state"] == "restarted"


def test_opencode_fleet_role_wiring():
    defaults = yaml.safe_load((OF / "defaults/main.yml").read_text())
    assert defaults["opencode_fleet_install_alias"] is False
    assert defaults["opencode_fleet_shadow_opencode"] is False
    assert defaults["opencode_fleet_install_tmux"] is True
    tasks = (OF / "tasks/main.yml").read_text()
    for needle in (
        "opencode_fleet.py",
        "opencode_session_index.py",
        "opencode_sessions.py",
        "opencode_remote.py",
        "opencode_session_reaper.py",
        "install_opencode_fleet_alias.sh",
        "hermes-opencode-session-index.timer",
        "hermes-opencode-session-reaper.timer",
        "tmux",
        "--shadow-opencode",
    ):
        assert needle in tasks, needle
    assert "hermes-opencode-session-reaper.service" in tasks
    # Reaper service is report-only by default (no --apply in the unit).
    assert "--apply" not in tasks


def test_playbooks_include_roles_and_t14_is_local_operator_only():
    node = yaml.safe_load((ROOT / "playbook-node.yml").read_text())
    roles = [r if isinstance(r, str) else r.get("role") for r in node[0]["roles"]]
    assert "99-public-edge-canary" in roles
    assert "99-opencode-fleet" in roles
    fleet = yaml.safe_load((ROOT / "playbook-fleet-tools.yml").read_text())
    fleet_roles = [r if isinstance(r, str) else r.get("role") for r in fleet[0]["roles"]]
    assert fleet[0]["hosts"] == "hermes"
    assert "99-public-edge-canary" in fleet_roles
    assert "99-opencode-fleet" in fleet_roles
    t14 = yaml.safe_load((ROOT / "playbook-t14-fleet-tools.yml").read_text())
    assert t14[0]["hosts"] == "router_peers"
    assert "99-public-edge-canary" in t14[0]["roles"]
    assert "99-opencode-fleet" in t14[0]["roles"]
    t14_vars = yaml.safe_load((ROOT / "host_vars/t14.yml").read_text())
    assert t14_vars["opencode_fleet_install_alias"] is True
    assert t14_vars["opencode_fleet_shadow_opencode"] is True
    assert t14_vars["public_edge_canary_fallback_tunnel"] is True
    assert t14_vars["public_edge_canary_fallback_tunnel_host"] == "node-f"
    assert t14_vars["public_edge_canary_fallback_tunnel_remote_port"] == 13000
    assert "bond.orangesync.tech" not in str(t14_vars.get("public_edge_canary_fallback_url", ""))
    node-f = yaml.safe_load((ROOT / "host_vars/node-f.yml").read_text())
    assert node-f["public_edge_relay_enabled"] is True
    assert node-f["public_edge_relay_port"] == 13000

    nvme = yaml.safe_load((ROOT / "host_vars/node-c.yml").read_text())
    assert nvme["public_edge_canary_fallback_url"].startswith("http://127.0.0.1:3000/")


def test_canary_exec_line_renders_cleanly():
    # Guard against the systemd newline-concatenation class caught earlier.
    defaults = yaml.safe_load((PE / "defaults/main.yml").read_text())
    assert "public_edge_canary.py" in defaults["public_edge_canary_exec"]
    assert "public_edge_canary_targets_args" in defaults["public_edge_canary_exec"]
    assert "orangesync.tech" in defaults["public_edge_canary_apex_url"]
    assert defaults["public_edge_canary_probe_apex"] is True
    import jinja2

    env = jinja2.Environment()
    rendered = env.from_string(defaults["public_edge_canary_targets_args"]).render(
        public_edge_canary_url="https://bond.orangesync.tech/api/dashboards/uid/hermes-fleet-health",
        public_edge_canary_apex_url="https://orangesync.tech/",
        public_edge_canary_probe_apex=True,
        public_edge_canary_fallback_url="http://127.0.0.1:13001/api/dashboards/uid/hermes-fleet-health",
    )
    assert "--target direct=https://bond.orangesync.tech" in rendered
    assert "--target apex=https://orangesync.tech/" in rendered
    assert "--target fallback=http://127.0.0.1:13001" in rendered
    unit = (PE / "tasks/main.yml").read_text()
    assert "ExecStart={{ public_edge_canary_exec }}" in unit


def test_site_canary_nodes_cover_placement_nodes():
    site = yaml.safe_load((ROOT / "site/hermes.yaml").read_text())
    canary = set(site["spec"]["observability"].get("canary_nodes") or [])
    placement = yaml.safe_load((ROOT / "state/fleet/placement.json").read_text())
    nodes = set(placement.get("node_capabilities") or {})
    assert canary == nodes, f"canary_nodes {sorted(canary)} != placement nodes {sorted(nodes)}"


def test_runbook_documents_mt6000_remedy_and_readiness():
    text = (ROOT / "docs/RUNBOOK-opencode-fleet.md").read_text()
    assert "mt6000_omr_check.py" in text
    assert "vps_subnet_or_dashboard_tls_blocked" in text
    assert "fleet_readiness.py" in text


def test_ansible_cfg_fact_cache_uses_controller_home():
    cfg = (ROOT / "ansible.cfg").read_text()
    assert "fact_caching_connection = ~/.ansible/factcache" in cfg
    assert "/home/fleet/.ansible/factcache" not in cfg
