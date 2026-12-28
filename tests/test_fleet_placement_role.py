"""Role 98 + runtime wiring contracts for placement/power/exporter."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "roles/98-fleet-placement"


def test_role_is_in_uniform_node_playbook():
    play = yaml.safe_load((ROOT / "playbook-node.yml").read_text())
    roles = play[0]["roles"]
    flattened = [r if isinstance(r, str) else r.get("role") for r in roles]
    assert "98-fleet-placement" in flattened
    # Must run before the roles that consume its placement facts.
    assert flattened.index("98-fleet-placement") < flattened.index("17-root-active")


def test_role_installs_scripts_state_and_exporter_unit():
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    for script in ("placement_registry.py", "fleet_power.py", "hermes_fleet_exporter.py"):
        assert script in defaults["fleet_placement_scripts"]
    for state in ("placement.json", "power.json", "nodes.json", "roles.json", "router.json"):
        assert state in defaults["fleet_placement_state_files"]
    assert defaults["fleet_exporter_port"] == 9104
    assert defaults["fleet_exporter_bind"] == "127.0.0.1"

    tasks = (ROLE / "tasks/main.yml").read_text()
    assert "placement_registry.py" in tasks
    assert "fleet_power.py" in tasks
    assert "check_mode: false" in tasks
    assert "inventory_hostname == fleet_observability_host" in tasks
    assert "Assert the Signal owner matches the placement registry" in tasks
    assert "hermes-fleet-exporter.service.j2" in tasks

    unit = (ROLE / "templates/hermes-fleet-exporter.service.j2").read_text()
    assert "hermes_fleet_exporter.py" in unit
    assert "--port {{ fleet_exporter_port }}" in unit
    assert "--bot-dir {{ bot_dir }}" in unit
    assert "--bind {{ fleet_exporter_bind }}" in unit

    # Render the unit exactly as Ansible does: the ExecStart must not glue the
    # next directive onto the command line (caught live: --probe-servicesRestart=always).
    import os

    import jinja2

    env = jinja2.Environment()
    env.filters["basename"] = os.path.basename
    rendered = env.from_string(unit).render(
        scripts_dir="/home/x/.hermes/scripts",
        home_dir="/home/x",
        hermes_operator_user="x",
        hermes_operator_home="/home/x",
        fleet_exporter_bind="127.0.0.1",
        fleet_exporter_port=9104,
        bot_dir="/home/x/.hermes/bot",
        fleet_placement_file="/home/x/.hermes/bot/placement.json",
        fleet_exporter_extra_args="--probe-services",
        fleet_coordinator_host="node-f",
        fleet_exporter_coordinator_url="http://node-f.fips:9110",
    )
    assert "--probe-servicesRestart" not in rendered
    assert "\nRestart=always" in rendered
    assert "--coordinator-url http://node-f.fips:9110 --probe-services\n" in rendered


def test_role_does_not_hardcode_an_observability_host():
    for p in ROLE.rglob("*"):
        if p.is_file():
            text = p.read_text()
            for host in ("node-c", "node-f", "node-a", "node-b"):
                assert host not in text, f"{p.relative_to(ROOT)} hardcodes {host}"


def test_roles_consume_placement_facts_with_fallback():
    router_mesh = yaml.safe_load((ROOT / "roles/16-router-mesh/defaults/main.yml").read_text())
    assert "fleet_shared_router_host" in router_mesh["router_mesh_leader_host"]
    peer = yaml.safe_load((ROOT / "roles/89-router-peer-client/defaults/main.yml").read_text())
    assert "fleet_egress_dns_host" in peer["router_peer_router_host"]
    assert "node-a" in peer["router_peer_router_host"]
    tbmg = yaml.safe_load((ROOT / "roles/86-tbmg-runner/defaults/main.yml").read_text())
    assert "fleet_egress_dns_host" in tbmg["tbmg_runner_gateway_host"]
    egress = yaml.safe_load((ROOT / "roles/42-egress-health/defaults/main.yml").read_text())
    assert "fleet_egress_host" in egress or "fleet_egress_anchor_host" in egress


def test_fleet_root_loads_placement_pin_as_fallback(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts/fleet"))
    import fleet_root as fr  # noqa: E402

    monkeypatch.setattr(fr, "BOT", tmp_path)
    (tmp_path / "placement.json").write_text(
        json.dumps({"singletons": {"shared-router": {"active": "node-a"}}})
    )
    assert fr.load_pin(tmp_path / "router.json") == "node-a"


def test_inventory_fleet_hosts_prefer_fips_over_lan_and_public():
    lines = (ROOT / "inventory.ini").read_text().splitlines()
    hosts: dict[str, list[str]] = {}
    for line in lines:
        if "fleet_hosts=" not in line or line.lstrip().startswith("#"):
            continue
        node = line.split()[0]
        for tok in line.split():
            if tok.startswith("fleet_hosts="):
                hosts[node] = [h for h in tok.split("=", 1)[1].split(",") if h]
    for node in ("node-b", "node-a", "node-c", "node-d", "node-e", "node-f"):
        assert hosts[node][0].startswith("fd"), f"{node} should try FIPS first: {hosts[node]}"
        # Public addresses must never be first.
        assert not hosts[node][0].startswith("23."), node


def test_obs_render_emits_hermes_fleet_scrape_job(tmp_path):
    import os
    import subprocess

    ti = os.environ.get("TOLLGATE_INGRESS_ROOT")
    if not ti or not (Path(ti) / "src/tollgate_ingress/site.py").is_file():
        pytest.skip("tollgate-ingress checkout not found; set TOLLGATE_INGRESS_ROOT")
    site = yaml.safe_load((ROOT / "site/hermes.yaml").read_text())
    assert site["spec"]["observability"]["fleet_exporter_port"] == 9104
    out = tmp_path / "site"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(ti) / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tollgate_ingress.cli",
            "site-render",
            "--site",
            str(ROOT / "site/hermes.yaml"),
            "--out",
            str(out),
        ],
        text=True,
        capture_output=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    scrape = yaml.safe_load((out / "observability/scrape.yml").read_text())
    jobs = {job["job_name"]: job for job in scrape["scrape_configs"]}
    assert "hermes-fleet" in jobs
    assert jobs["hermes-fleet"]["static_configs"][0]["targets"] == ["127.0.0.1:9104"]
