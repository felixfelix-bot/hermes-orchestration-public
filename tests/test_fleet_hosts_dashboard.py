#!/usr/bin/env python3
"""Fleet host dashboard + metrics transport — invariants that matter.

Run:
  python3 -m pytest tests/test_fleet_hosts_dashboard.py -q

Each test names the failure it prevents. None of these are style checks.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
DASH = REPO / "dashboards" / "hermes-fleet-hosts.json"
TUNNEL_ROLE = REPO / "roles" / "88-fleet-metrics-tunnel"
OBS_ROLE = REPO / "roles" / "99-observability"
PLAYBOOK = REPO / "playbook-fleet-metrics.yml"


def _dash() -> dict:
    return json.loads(DASH.read_text(encoding="utf-8"))


def _targets(d: dict):
    for p in d["panels"]:
        for t in p.get("targets", []):
            if t.get("expr"):
                yield p, t


# ── the dashboard is honest about its own coverage ──────────────────────────
def test_dashboard_says_it_plots_targets_not_nodes():
    """A fleet dashboard showing 2 of 15 machines and looking healthy is the
    same lie as a converge that matched no hosts. It must say what it plots."""
    d = _dash()
    text = " ".join(
        p.get("options", {}).get("content", "")
        for p in d["panels"] if p.get("type") == "text"
    ).lower()
    assert "target" in text and ("not" in text and "node" in text), (
        "the dashboard must state that it plots scrape targets, not every node"
    )


def test_dashboard_shows_configured_vs_reporting_targets():
    """The pair that makes a missing machine visible: targets CONFIGURED vs
    targets UP. Without both, a node dropped from the scrape is invisible."""
    d = _dash()
    titles = {p.get("title", "").lower() for p in d["panels"]}
    assert any("reporting" in t for t in titles), "need a 'hosts reporting' stat"
    assert any("configured" in t for t in titles), "need a 'targets configured' stat"
    assert any("down" in t for t in titles), "need a 'targets down' stat"


def test_dashboard_has_a_disappearing_host_panel():
    """`up` per target is what shows a machine silently vanishing."""
    d = _dash()
    exprs = [t["expr"] for _, t in _targets(d)]
    assert any("up{" in e for e in exprs), "need an `up{...}` per-target panel"


def test_every_expr_is_promql_shaped():
    """Catch a malformed expression before it renders 'No data' forever."""
    d = _dash()
    for p, t in _targets(d):
        e = t["expr"].strip()
        assert e, f"{p['title']}: empty expr"
        assert not e.lower().startswith("select "), f"{p['title']}: SQL, not PromQL"
        # balanced parens/braces — the common hand-edit breakage
        assert e.count("(") == e.count(")"), f"{p['title']}: unbalanced parens"
        assert e.count("{") == e.count("}"), f"{p['title']}: unbalanced braces"


def test_dashboard_pins_the_datasource_uid():
    """An unpinned datasource silently resolves to whatever is default — which is
    how a dashboard starts plotting the wrong store after a stack change."""
    d = _dash()
    for p in d["panels"]:
        if p.get("type") == "text":
            continue
        ds = p.get("datasource")
        assert ds and ds.get("uid"), f"{p.get('title')}: no datasource uid"
        for t in p.get("targets", []):
            assert t.get("datasource", {}).get("uid"), (
                f"{p.get('title')}: target without datasource uid"
            )


def test_dashboard_is_not_ui_editable():
    """Provisioning is the only source of dashboards in this stack; a UI edit is
    lost on the next converge, so it must not be offered."""
    assert _dash().get("editable") is False


# ── the transport is what makes the dashboard true ──────────────────────────
def test_tunnel_role_refuses_to_run_off_the_metrics_host():
    """A tunnel built on the wrong host forwards nothing and looks active."""
    tasks = (TUNNEL_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "inventory_hostname == fleet_metrics_host" in tasks, (
        "the role must assert it runs on the metrics host"
    )


def test_tunnel_role_fails_on_an_empty_target_list():
    """Zero targets must be an error, not a green no-op."""
    tasks = (TUNNEL_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "fleet_metrics_targets | length > 0" in tasks


def test_tunnel_role_rejects_duplicate_local_ports():
    """Two tunnels on one port: the second fails to bind, and the first node's
    metrics get scraped under the second node's name."""
    tasks = (TUNNEL_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "unique | length" in tasks, "no duplicate-local-port assertion"


def test_tunnel_binds_loopback_only():
    """A tunnel on 0.0.0.0 publishes every node's metrics to the LAN."""
    defaults = (TUNNEL_ROLE / "defaults" / "main.yml").read_text(encoding="utf-8")
    assert re.search(r"fleet_metrics_bind:\s*127\.0\.0\.1", defaults), (
        "tunnel must bind 127.0.0.1"
    )
    assert "0.0.0.0" not in re.sub(r"#.*", "", defaults)


def test_tunnel_uses_exitonforwardfailure():
    """Without it ssh stays 'active' after a refused forward, so the unit looks
    healthy while the scrape silently gets nothing."""
    tasks = (TUNNEL_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "ExitOnForwardFailure=yes" in tasks


def test_node_exporter_binds_loopback_not_public():
    """The exporter is reached over the tunnel; binding 0.0.0.0 collides with
    node-b's resource-monitor on :9100 and exposes metrics to the LAN."""
    tasks = (OBS_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "observability_node_exporter_bind" in tasks
    assert "0.0.0.0:{{ observability_node_exporter_port }}" not in tasks


def test_exporter_port_collision_is_detected_not_ignored():
    """node-b already runs resource-monitor on :9100. Blindly binding there gives a
    restart loop and a dashboard missing that node."""
    tasks = (OBS_ROLE / "tasks" / "main.yml").read_text(encoding="utf-8")
    assert "obs_port_in_use" in tasks
    assert "observability_node_exporter_alt_port" in tasks


# ── targeting, the recurring defect ─────────────────────────────────────────
def test_playbook_targets_hermes():
    play = PLAYBOOK.read_text(encoding="utf-8")
    active = [ln for ln in play.splitlines() if not ln.lstrip().startswith("#")]
    assert any(re.match(r"^\s*hosts:\s*hermes\s*$", ln) for ln in active), (
        "fleet metrics must target hosts: hermes"
    )
    assert not any(re.match(r"^\s*hosts:\s*(fleet|workers)\s*$", ln) for ln in active)


def test_scrape_fragment_labels_every_target_with_a_node():
    """Every tunnel presents as 127.0.0.1:<port>. Without a `node` label the
    fleet collapses into one anonymous series and the dashboard lies.

    Uniqueness is per-JOB, not global: node-f legitimately appears as the mt6000
    exporter host, the labgrid bench host AND a fleet node — three different
    roles scraped by three different jobs. A global uniqueness check would
    forbid that.
    """
    import yaml
    frag = (REPO / "observability" / "fleet-nodes-scrape.fragment.yml").read_text(encoding="utf-8")
    cfg = yaml.safe_load(frag)
    for job in cfg["scrape_configs"]:
        name = job["job_name"]
        targets = [t for sc in job.get("static_configs", []) for t in sc.get("targets", [])]
        labels = [sc.get("labels", {}).get("node") for sc in job.get("static_configs", [])]
        assert targets, f"{name}: defines no targets"
        assert all(labels), f"{name}: a static_config has no `node` label"
        assert len(labels) == len(targets), (
            f"{name}: {len(targets)} targets but {len(labels)} node labels"
        )
        assert len(set(labels)) == len(labels), (
            f"{name}: duplicate node labels {sorted(labels)}"
        )
