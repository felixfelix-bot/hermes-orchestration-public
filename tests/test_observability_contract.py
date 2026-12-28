"""Contracts for the MT6000 aggregation and the thin tollgate-ingress wrapper.

The generic observability role, renderer and dashboard live in
OpenTollGate/tollgate-ingress. This repository owns the site input
(`site/hermes.yaml`) and the wrapper that validates, renders and applies it.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
EXP = ROOT / "roles/90-mt6000-exporter"
SITE = ROOT / "site/hermes.yaml"


def _ti_root() -> Path | None:
    candidates = [
        os.environ.get("TOLLGATE_INGRESS_ROOT"),
        ROOT.parent / "tollgate-ingress",
        Path.home() / "worktrees/tollgate-ingress",
    ]
    for candidate in candidates:
        if candidate and (Path(candidate) / "src/tollgate_ingress/site.py").is_file():
            return Path(candidate)
    return None


def test_aggregation_is_config_as_code():
    host_vars = yaml.safe_load((ROOT / "host_vars/mt6000.yml").read_text())
    assert host_vars["mt6000_wan4_multipath"] == "on"

    apply_remote = (ROOT / "scripts/fleet/mt6000_omr_client_apply.remote.sh").read_text()
    assert "MT6000_WAN4_MULTIPATH" in apply_remote
    assert "openmptcprouter.wan4.multipath" in apply_remote

    verify_remote = (ROOT / "scripts/fleet/mt6000_omr_verify.remote.sh").read_text()
    assert "EXPECTED_WAN4_MULTIPATH" in verify_remote
    assert "wired EnterSSID endpoint is not backup" in verify_remote


def test_site_file_is_the_authoritative_thin_input():
    site = yaml.safe_load(SITE.read_text())
    assert site["apiVersion"] == "tollgate/v1"
    assert site["metadata"]["name"] == "hermes"

    nodes = {node["name"]: node for node in site["spec"]["nodes"]}
    assert nodes["mt6000"]["addresses"]["lan"] == "192.0.2.50.1"
    assert nodes["nr7101"]["dhcp"]["range"] == "251-251"
    assert nodes["node-a"]["roles"] == ["bond-exporter"]
    assert "node-f" not in nodes
    assert "mt6000_tunnel" not in site["spec"]["observability"]

    legs = {leg["id"]: leg for leg in site["spec"]["wan_legs"]}
    assert set(legs) == {"wan3", "wan4", "wwan5"}
    assert legs["wan3"]["kind"] == "cellular"
    assert legs["wan3"]["mptcp"]["backup"] is True
    assert legs["wan4"]["mptcp"]["backup"] is False
    assert legs["wwan5"]["mptcp"]["backup"] is False

    obs = site["spec"]["observability"]
    assert obs["public_hostname"] == "bond.orangesync.tech"
    assert obs["anonymous_viewer"] is True
    assert obs["public_admin"] is False
    assert obs["dns_proxied"] is True


def test_wrapper_renders_and_applies_the_generic_role():
    render = (ROOT / "scripts/fleet/obs_render.sh").read_text()
    apply = (ROOT / "scripts/fleet/obs_apply.sh").read_text()
    lib = (ROOT / "scripts/fleet/obs_lib.sh").read_text()

    assert "tollgate_ingress.cli site-validate" in render
    assert "tollgate_ingress.cli site-render" in render
    assert "ANSIBLE_ROLES_PATH" in apply
    assert "group_vars/all.yml" in apply
    assert "TOLLGATE_INGRESS_ROOT" in lib

    makefile = (ROOT / "Makefile").read_text()
    for target in (
        "obs-render:",
        "obs-apply:",
        "obs-dashboard:",
        "obs-status:",
        "ingress-apply:",
        "dns-apply:",
        "dns-dry-run:",
    ):
        assert target in makefile, target
    assert "./scripts/fleet/obs_apply.sh" in makefile
    assert "./scripts/fleet/ingress_apply.sh" in makefile
    assert "./scripts/fleet/dns_apply.sh" in makefile


def test_dashboard_and_role_live_in_tollgate_ingress():
    ti = _ti_root()
    if ti is None:
        pytest.skip("tollgate-ingress checkout not found; set TOLLGATE_INGRESS_ROOT")
    dashboard = json.loads((ti / "dashboards/mt6000-bond.json").read_text())
    assert dashboard["uid"] == "mt6000-bond"
    assert dashboard["title"] == "MT6000 Multi-WAN Bond"
    assert len(dashboard["panels"]) == 30
    titles = {panel["title"] for panel in dashboard["panels"]}
    for needle in (
        "MT6000 CPU",
        "VPS CPU",
        "Links down",
        "Active WANs (of 3)",
        "Link status, share and health",
        "Scrape / mesh health",
        "Telemetry age",
    ):
        assert needle in titles, needle
    role = ti / "ansible/roles/observability/tasks/main.yml"
    assert role.is_file()
    assert "scrape.yml.j2" in role.read_text()


def test_exporter_covers_per_leg_and_link_metrics():
    body = (ROOT / "scripts/fleet/mt6000_exporter.py").read_text()
    for needle in (
        "mt6000_leg_rx_bytes_total",
        "mt6000_leg_tx_bytes_total",
        "mt6000_leg_latency_ms",
        "mt6000_leg_loss_pct",
        "mt6000_mptcp_endpoints",
        "mt6000_mptcp_local_addr_used_max",
        "mt6000_link_speed_mbps",
        "mt6000_wifi_bitrate_mbps",
        "mt6000_ap_client_tx_bitrate_mbps",
        "nr7101_usb0_rx_bytes_total",
        "mt6000_cpu_busy_ratio",
        "mt6000_memory_used_ratio",
        "fips0",
    ):
        assert needle in body, needle


def test_exporter_unit_and_access_helper():
    unit = (EXP / "templates/mt6000-exporter.service.j2").read_text()
    assert "User={{ mt6000_exporter_user }}" in unit
    assert "EXPORTER_PORT" in unit
    assert "/mt6000_exporter.py" in unit

    helper = (ROOT / "scripts/fleet/obs_dashboard.sh").read_text()
    assert "ssh" in helper
    assert "127.0.0.1:3000" in helper
    assert "LOCAL_PORT" in helper
    status = (ROOT / "scripts/fleet/obs_status.sh").read_text()
    assert 'max(up{job="mt6000"})' in status


def test_playbook_and_docs_exist():
    assert (ROOT / "playbook-observability.yml").is_file()
    assert (ROOT / "docs/OBSERVABILITY.md").is_file()
    assert (ROOT / "docs/PLAN-observability-bond-dashboard-2026-12-08.md").is_file()
    assert (ROOT / "docs/PLAN-observability-cpu-bottleneck-2026-12-08.md").is_file()
    playbook = (ROOT / "playbook-observability.yml").read_text()
    assert "hosts: observability" in playbook
    assert "- observability" in playbook
    assert SITE.is_file()


def test_exporter_runs_on_node-a_and_is_retired_on_node-f():
    node-a = yaml.safe_load((ROOT / "host_vars/node-a.yml").read_text())
    assert node-a["mt6000_omr_canary_enabled"] is True
    assert node-a["mt6000_exporter_home"] == "/home/fleet"
    assert node-a["mt6000_exporter_key"] == "/home/fleet/.ssh/id_ed25519"

    node-f = yaml.safe_load((ROOT / "host_vars/node-f.yml").read_text())
    assert node-f["mt6000_omr_canary_enabled"] is False
    assert node-f["mt6000_exporter_enabled"] is False

    defaults = (EXP / "defaults/main.yml").read_text()
    for needle in (
        "mt6000_exporter_enabled: true",
        "mt6000_exporter_key:",
        "mt6000_exporter_scrape_source:",
        "ansible_env.HOME",
    ):
        assert needle in defaults, needle
    unit = (EXP / "templates/mt6000-exporter.service.j2").read_text()
    assert "MT6000_KEY={{ mt6000_exporter_key }}" in unit
    assert "EXPORTER_BIND={{ mt6000_exporter_bind }}" in unit
    tasks = (EXP / "tasks/main.yml").read_text()
    assert "Retire the exporter when disabled" in tasks
    assert "mt6000_exporter_enabled | bool" in tasks
    playbook = (ROOT / "playbook-mt6000-exporter.yml").read_text()
    assert "hosts: bond_exporters" in playbook
    assert "hosts: node-f" in playbook
    inventory = (ROOT / "inventory.ini").read_text()
    assert "[bond_exporters]\nnode-a" in inventory


def test_site_render_scrapes_node-a_directly(tmp_path):
    ti = _ti_root()
    if ti is None:
        pytest.skip("tollgate-ingress checkout not found; set TOLLGATE_INGRESS_ROOT")
    out = tmp_path / "site"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ti / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "tollgate_ingress.cli",
            "site-render",
            "--site",
            str(SITE),
            "--out",
            str(out),
        ],
        text=True,
        capture_output=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    scrape = yaml.safe_load((out / "observability/scrape.yml").read_text())
    mt = next(job for job in scrape["scrape_configs"] if job["job_name"] == "mt6000")
    target = mt["static_configs"][0]["targets"][0]
    assert "fd00:db8::1" in target
    assert target.endswith(":9101")
    assert mt["static_configs"][0]["labels"]["node"] == "node-a"
    group_vars = yaml.safe_load((out / "group_vars/all.yml").read_text())
    assert group_vars["obs_mt6000_tunnel_enabled"] is False
    assert group_vars["observability"]["dns_proxied"] is True
