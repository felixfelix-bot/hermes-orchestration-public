#!/usr/bin/env python3
"""99-observability — role + exporter invariants.

Run:
  python3 -m pytest tests/test_observability_role.py -q

These pin the things that failed silently in the past, not the things that are
merely nice. Each test names the failure it prevents.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ROLE = REPO / "roles" / "99-observability"
EXPORTER = REPO / "scripts" / "monitors" / "hermes_metrics_exporter.py"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


# ── the vacuous-green class ─────────────────────────────────────────────────
def test_playbook_targets_a_group_node-f_is_in():
    """2026-11-13: playbook-live-router declared `hosts: fleet` (node-b+node-a
    only) while node-f — the node running the router — lives in [hermes]. Every
    converge reported ok having matched nothing. Node exporters belong on every
    node, so the play must target the group every node is in."""
    play = _read(REPO / "playbook-observability.yml")
    assert re.search(r"^\s*hosts:\s*hermes\s*$", play, re.M), (
        "playbook must target `hosts: hermes`, not fleet/workers"
    )
    # Only the ACTIVE key matters; the comment above it quotes the old broken
    # value to explain the bug, and must not trip this assertion.
    active = [ln for ln in play.splitlines() if not ln.lstrip().startswith("#")]
    assert not any(re.search(r"^\s*hosts:\s*(fleet|workers)\s*$", ln) for ln in active)


def test_role_roster_includes_the_playbook():
    play = _read(REPO / "playbook-observability.yml")
    assert "99-observability" in play


# ── binary provenance ───────────────────────────────────────────────────────
def test_every_binary_has_a_real_sha256():
    """A converge that downloads an unpinned tarball is not reproducible, and a
    placeholder hash silently becomes 'whatever upstream served today'."""
    defaults = _read(ROLE / "defaults" / "main.yml")
    for name in ("node_exporter", "prometheus", "grafana"):
        block = re.search(rf"{name}:\s*\n(?:.*\n)*?    sha256:\s*\"([0-9a-f]+)\"", defaults)
        assert block, f"{name} has no sha256 pin"
        h = block.group(1)
        assert len(h) == 64 and h != "0" * 64, f"{name} sha256 looks fake: {h}"
        assert "PLACEHOLDER" not in h.upper()


def test_downloads_verify_against_the_pin():
    """The hash must be passed to get_url as a checksum, not merely stored."""
    tasks = _read(ROLE / "tasks" / "main.yml")
    checks = re.findall(r"checksum:\s*\"sha256:\{\{\s*observability_binaries\.\w+\.sha256\s*\}\}\"", tasks)
    assert len(checks) == 3, f"expected 3 verified downloads, found {len(checks)}"


# ── the exporter's honesty contract ─────────────────────────────────────────
def test_exporter_never_fabricates_a_zero_on_failure():
    """A metric that lies is worse than an absent one. An unreachable endpoint
    must yield NO series, not 0 — otherwise 'source is down' looks like 'lane is
    empty', which is exactly the confusion that hid the quota bug."""
    src = _read(EXPORTER)
    # _get_json must return None (not {}) on failure
    assert re.search(r"except \([\w., ]*\):\s*\n\s*return None", src), (
        "_get_json must return None on failure"
    )
    # and the empty-scrape case must be announced in-band
    assert "hermes_exporter_collectors_returning_nothing" in src


def test_exporter_keeps_source_as_a_label():
    """The whole point: proxy and tracker readings are separate series so they
    can be compared. Collapsing them into one number re-creates the bug."""
    src = _read(EXPORTER)
    assert '"source": "proxy"' in src
    assert '"source": "tracker"' in src


def test_exporter_is_read_only():
    """It runs every 30s on a control node. It must spend nothing and write
    nothing but its own stdout."""
    src = _read(EXPORTER)
    for forbidden in ("requests.post", "urlopen(req", "method=\"POST\""):
        assert forbidden not in src
    assert "mode=ro" in src, "sqlite access must be read-only"


def test_exporter_once_mode_emits_valid_exposition():
    """Exercise the real code path, not a mock: run --once and parse the output."""
    import subprocess

    proc = subprocess.run(
        [sys.executable, str(EXPORTER), "--once"],
        capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr[-800:]
    body = [ln for ln in proc.stdout.splitlines() if ln and not ln.startswith("#")]
    assert body, "exporter produced no series at all"
    # every non-comment line must be `metric{labels} value`
    bad = [ln for ln in body if not re.match(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})?\s+\S+$", ln)]
    assert not bad, f"malformed exposition lines: {bad[:3]}"
    # and values must be numeric
    for ln in body:
        val = ln.rsplit(" ", 1)[1]
        float(val)  # raises if not numeric


# ── the store must survive a control-plane failover ─────────────────────────
def test_metrics_store_is_not_on_the_control_plane():
    """HA doc excludes node-b from placement; putting the store there means the
    outage's own history survives the outage. On the VM it would not."""
    defaults = _read(ROLE / "defaults" / "main.yml")
    assert re.search(r"observability_server_default \| default\('node-b'\)", defaults), (
        "the metrics store must default to node-b, which HA excludes from placement"
    )


def test_grafana_is_provisioned_from_disk():
    """UI-edited dashboards are lost on converge. Provisioning as code means the
    dashboard in the repo IS the dashboard, or the converge is a lie."""
    tasks = _read(ROLE / "tasks" / "main.yml")
    assert "grafana-provisioning/dashboards" in tasks
    assert (ROLE / "files" / "grafana-dashboards" / "hermes-fleet-overview.json").exists()


def test_dashboard_contains_the_divergence_panel():
    """The one panel that would have caught the quota bug on day one."""
    dash = json.loads(
        _read(ROLE / "files" / "grafana-dashboards" / "hermes-fleet-overview.json")
    )
    exprs = " ".join(
        t.get("expr", "") for p in dash["panels"] for t in p.get("targets", [])
    )
    assert "source=\"proxy\"" in exprs and "source=\"tracker\"" in exprs, (
        "dashboard needs a panel comparing the two quota readings"
    )


def test_alert_delivery_is_reachable():
    """A monitor with no reader is how 'Pricing health monitor' died 15 times
    unnoticed (role 52). Alerts must not default to `local`."""
    defaults = _read(ROLE / "defaults" / "main.yml")
    assert "deliver: \"local\"" not in defaults
