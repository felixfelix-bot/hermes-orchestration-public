#!/usr/bin/env python3
"""Contract tests: OpenCode router resilience, explicit quality tiers, cost display.

Pins the 2026-12-26 fix for "opencode dies when Ollama Cloud dies":
  * T14's peer tunnel dials the ACTIVE router pin (node-f) over the token-authed
    FIPS mesh relay (:9099), never the stale node-a :9098 sidecar or node-f's
    unauthenticated loopback proxy;
  * the tunnel supports IPv6 remote binds and dual-stack SSH;
  * the OpenCode catalog exposes explicit quality tiers (high/medium/low) with
    a fail-closed medium default, a live small_model, and no dead :8008 provider;
  * every catalog model carries a declared `cost: {input, output}` ($/M) so
    OpenCode shows dollars; zai_usage.db remains the billing source of truth.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import yaml
from jinja2 import Template

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles" / "89-router-peer-client"
DEFAULTS = yaml.safe_load((ROLE / "defaults" / "main.yml").read_text())
TASKS = (ROLE / "tasks" / "main.yml").read_text()
TUNNEL = (ROOT / "scripts" / "fleet" / "cw-router-tunnel.sh").read_text()
INV = (ROOT / "inventory.ini").read_text()
CONFIG = json.loads((ROOT / "state/opencode/opencode.json").read_text())
COSTS = json.loads((ROOT / "state/opencode/model_costs.json").read_text())
TIERS = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())["tiers"]
ROUTER_PIN = json.loads((ROOT / "state/fleet/router.json").read_text())


def _peer_line() -> str:
    return next(
        l for l in INV.splitlines()
        if l.startswith("t14 ") and "router_peer_enabled=true" in l)


def test_tunnel_supports_ipv6_remote_bind_and_dualstack():
    assert "CW_ROUTER_REMOTE_BIND" in TUNNEL
    assert "AddressFamily=any" in TUNNEL
    # IPv6 literals must be bracketed in ssh -L's target.
    assert "*:" in TUNNEL and "]" in TUNNEL
    subprocess.run(["bash", "-n", str(ROOT / "scripts/fleet/cw-router-tunnel.sh")],
                   check=True)


def test_tunnel_executes_bracketed_ipv6_argv_and_rejects_loopback(tmp_path):
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    argv = tmp_path / "ssh.argv"
    (fakebin / "nc").write_text("#!/bin/sh\nexit 0\n")
    (fakebin / "ssh").write_text("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$ARGV\"\nexit 0\n")
    (fakebin / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for p in fakebin.iterdir():
        p.chmod(0o755)
    env = {"PATH": f"{fakebin}:{__import__('os').environ['PATH']}", "HOME": str(tmp_path),
           "ARGV": str(argv), "CW_ROUTER_SSH_BIN": str(fakebin / "ssh"),
           "CW_ROUTER_TARGETS": "node-f.fips", "CW_ROUTER_REMOTE_PORT": "9099",
           "CW_ROUTER_REMOTE_BIND": "fd00:db8::1"}
    subprocess.run(["timeout", "1", "bash", str(ROOT / "scripts/fleet/cw-router-tunnel.sh")],
                   env=env, check=False)
    actual = argv.read_text()
    assert "AddressFamily=any" in actual
    assert "127.0.0.1:9099:[fd00:db8::1]:9099" in actual
    env["CW_ROUTER_REMOTE_BIND"] = "127.0.0.1"
    result = subprocess.run(["bash", str(ROOT / "scripts/fleet/cw-router-tunnel.sh")], env=env,
                            capture_output=True, text=True)
    assert result.returncode == 64
    assert "refusing loopback" in result.stderr


def test_role_89_tracks_active_router_pin_and_mesh_relay():
    assert ROUTER_PIN["active"] == "node-f"
    assert "router.json" in DEFAULTS["router_peer_active_router"]
    assert DEFAULTS["router_peer_router_host"].endswith(".fips")
    assert DEFAULTS["router_peer_remote_port"] == 9099
    assert "hostvars" in DEFAULTS["router_peer_remote_bind"]
    assert DEFAULTS["router_peer_share_token_remote"].endswith("router_token")
    assert "CW_ROUTER_REMOTE_BIND" in TASKS
    assert "-o AddressFamily=any" in TASKS
    # The peer must NOT hardcode a router host in inventory: host, remote bind
    # and SSH user all derive from the single router.json active pin.
    assert "router_peer_router_host=" not in _peer_line()
    assert "router_peer_router_host=node-f.fips" not in INV
    assert "router_peers" in (ROOT / "playbook-router-peer-open.yml").read_text()


def test_remote_bind_never_falls_back_to_unauthenticated_loopback():
    # A missing active-router fleet_hosts entry must yield "" (assert fails
    # closed), never 127.0.0.1, which on :9099 is the unauthenticated proxy.
    bind = DEFAULTS["router_peer_remote_bind"]
    assert "127.0.0.1" not in bind
    assert "hostvars" in bind and "fleet_hosts" in bind
    assert "never a loopback" in TASKS or "loopback :9099" in TASKS
    assert "router_peer_remote_bind | string | length > 0" in TASKS
    assert "== 9099" in TASKS and "127.0.0.1" in TASKS


def test_peer_template_renders_canonical_catalog_with_secret_ref():
    tpl = (ROLE / "templates" / "opencode.json.j2").read_text()
    doc = json.loads(Template(tpl).render(
        repo_dir=str(ROOT),
        router_peer_secret_file="/home/x/.config/opencode/secrets/router_share.key",
    ))
    assert doc["provider"]["zaiproxy"]["options"]["apiKey"] == \
        "{file:/home/x/.config/opencode/secrets/router_share.key}"
    assert doc["provider"]["zaiproxy"]["options"]["baseURL"] == "http://127.0.0.1:9099/"
    assert doc["provider"]["zaiproxy"]["models"] == CONFIG["provider"]["zaiproxy"]["models"]
    assert doc["model"] == CONFIG["model"] == "zaiproxy/tier/fleet-3"
    assert doc["small_model"] == CONFIG["small_model"] == "zaiproxy/tier/fleet-1"


def test_explicit_quality_tiers_and_live_small_model():
    models = CONFIG["provider"]["zaiproxy"]["models"]
    for tier in ("tier/fleet-1", "tier/fleet-2", "tier/fleet-3",
                 "tier/fleet-4", "tier/fleet-5", "tier/auto"):
        assert tier in models, tier
    assert "routstr" not in CONFIG["provider"], "dead :8008 provider must be removed"
    assert "127.0.0.1:8008" not in json.dumps(CONFIG)
    for name in ("tier/fleet-1", "tier/fleet-2", "tier/fleet-3",
                 "tier/fleet-4", "tier/fleet-5"):
        assert TIERS[name]["fallback_policy"] == "fail_closed", name


def test_every_catalog_model_declares_cost():
    models = CONFIG["provider"]["zaiproxy"]["models"]
    assert COSTS["billing_source_of_truth"] == "~/.hermes/bot/zai_usage.db (cost_usd)"
    for mid, entry in models.items():
        cost = entry.get("cost")
        assert isinstance(cost, dict), f"{mid} has no cost block"
        assert set(cost) == {"input", "output"}, (mid, cost)
        assert all(isinstance(cost[k], (int, float)) and cost[k] >= 0
                   for k in ("input", "output")), (mid, cost)
    # Representative measured rates from node-f's zai_usage.db (7d blended $/M).
    assert COSTS["models"]["deepseek/deepseek-flash"]["usd_per_M"] == 0.014
    assert COSTS["models"]["gpt-6-astra"]["usd_per_M"] == 0.4
    # The generator's --check validates coverage, limits and cost shape.
    subprocess.run([str(ROOT / "scripts/fleet/gen_opencode_catalog.py"),
                    "--check", str(ROOT / "state/opencode/opencode.json")],
                   check=True, capture_output=True, text=True)
    # The peer template (with its {file:} Jinja token rendered) must also pass.
    import tempfile
    from jinja2 import Template
    rendered = Template(
        (ROOT / "roles/89-router-peer-client/templates/opencode.json.j2").read_text()
    ).render(router_peer_secret_file="/tmp/router_share.key")
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=True) as fh:
        fh.write(rendered)
        fh.flush()
        subprocess.run([str(ROOT / "scripts/fleet/gen_opencode_catalog.py"),
                        "--check", fh.name], check=True,
                       capture_output=True, text=True)


def test_fail_closed_and_cost_visibility_wiring():
    flat = (ROOT / "scripts/engine/flat_router.py").read_text()
    proxy = (ROOT / "scripts/engine/zai_proxy.py").read_text()
    vis = (ROOT / "scripts/engine/src/route_visibility.py").read_text()
    # An empty qualified pool in a fail_closed tier returns inf, never a
    # below-floor substitute; zai_proxy propagates that as a hard 503.
    assert "empty_pool_fail_closed" in flat
    assert '== "fail_closed"' in flat
    assert "X-Hermes-Effective-Cost-Per-M" in vis
    assert "end_headers" in proxy and "route_headers" in proxy
    # Billing truth is the ledger (cost_usd + cost_source); response usage.cost
    # is lane-dependent upstream, not a proxy guarantee.
    assert "cost_usd=_oc_cost, cost_source=_oc_cost_src" in proxy
