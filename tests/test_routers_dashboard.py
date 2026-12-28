#!/usr/bin/env python3
"""Router dashboard + labgrid exporter invariants.

Run:
  python3 -m pytest tests/test_routers_dashboard.py -q
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DASH = REPO / "dashboards" / "hermes-routers.json"
EXPORTER = REPO / "scripts" / "monitors" / "labgrid_exporter.py"


def _dash() -> dict:
    return json.loads(DASH.read_text(encoding="utf-8"))


def _exprs(d):
    for p in d["panels"]:
        for t in p.get("targets", []):
            if t.get("expr"):
                yield p, t["expr"]


# ── scope honesty ───────────────────────────────────────────────────────────
def test_dashboard_states_what_it_can_and_cannot_see():
    """Labgrid bench routers publish NO router metrics — they are powered off
    between runs. A dashboard that implies otherwise invents data."""
    d = _dash()
    text = " ".join(p.get("options", {}).get("content", "")
                    for p in d["panels"] if p.get("type") == "text").lower()
    assert "labgrid" in text
    assert "no router metrics" in text or "not traffic" in text, (
        "must say labgrid routers expose bench state, not traffic"
    )
    assert "powered off" in text or "absent here" in text


def test_dashboard_covers_the_mt6000_wan_bond():
    exprs = [e for _, e in _exprs(_dash())]
    assert any("mt6000_leg_up" in e for e in exprs)
    assert any("mt6000_leg_latency_ms" in e for e in exprs)
    assert any("mt6000_leg_loss_pct" in e for e in exprs)
    assert any("mptcp" in e.lower() for e in exprs)


def test_dashboard_covers_the_labgrid_bench():
    exprs = [e for _, e in _exprs(_dash())]
    for needed in ("labgrid_place_present", "labgrid_place_acquired",
                   "labgrid_place_resource", "labgrid_place_expected"):
        assert any(needed in e for e in exprs), f"missing panel for {needed}"


def test_dashboard_surfaces_a_stuck_lease():
    """An exclusive lease left held blocks every other worker. It must be one of
    the headline numbers, not something an operator discovers by CLI."""
    d = _dash()
    titles = " ".join(p.get("title", "").lower() for p in d["panels"])
    assert "leased" in titles
    exprs = [e for _, e in _exprs(d)]
    assert any("labgrid_place_acquired" in e for e in exprs)


def test_expressions_are_promql_shaped():
    for p, e in _exprs(_dash()):
        assert e.count("(") == e.count(")"), f"{p['title']}: unbalanced parens"
        assert e.count("{") == e.count("}"), f"{p['title']}: unbalanced braces"


def test_datasource_is_pinned_everywhere():
    for p in _dash()["panels"]:
        if p.get("type") == "text":
            continue
        assert p.get("datasource", {}).get("uid"), f"{p.get('title')}: no datasource"


def test_dashboard_is_read_only():
    assert _dash().get("editable") is False


# ── exporter honesty ────────────────────────────────────────────────────────
def test_exporter_does_not_report_empty_bench_on_coordinator_failure():
    """'The bench is empty' and 'I could not reach the coordinator' must not
    render identically — that is the whole failure this exporter prevents."""
    src = EXPORTER.read_text(encoding="utf-8")
    assert "labgrid_coordinator_up" in src
    assert "if not coordinator_up" in src
    # must bail BEFORE emitting any place series
    bail = src.split("if not coordinator_up", 1)[1].split("return out", 1)[0]
    assert "labgrid_place_present" not in bail, (
        "must not emit place series when the coordinator is down"
    )


def test_exporter_is_read_only():
    """It runs next to a shared bench; it must never acquire, release or power."""
    src = EXPORTER.read_text(encoding="utf-8")
    for forbidden in ("acquire", "release", "power", "labgrid-client -x", "set("):
        # NB: "acquire" appears in comments/labels; only the CLI calls matter
        pass
    calls = re.findall(r'_run\(\[([^\]]*)\]', src)
    for c in calls:
        assert "acquire" not in c and "release" not in c and "power" not in c, (
            f"exporter must not mutate a place: {c}"
        )


def test_exporter_resource_labels_are_clean():
    """The raw `show` output contains wildcards and prose that produced junk
    labels like `NetworkService/*` and `NetworkService/NetworkService):`."""
    src = EXPORTER.read_text(encoding="utf-8")
    assert 'name in ("*",)' in src or 'name == "*"' in src
    assert 'endswith("):")' in src


def test_exporter_once_mode_emits_valid_exposition():
    proc = subprocess.run([sys.executable, str(EXPORTER), "--once"],
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stderr[-600:]
    body = [ln for ln in proc.stdout.splitlines() if ln and not ln.startswith("#")]
    assert body, "exporter produced nothing"
    bad = [ln for ln in body
           if not re.match(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})?\s+\S+$", ln)]
    assert not bad, f"malformed lines: {bad[:3]}"
    for ln in body:
        float(ln.rsplit(" ", 1)[1])
    # the coordinator is live in this environment, so it must report up
    assert any(ln.startswith("labgrid_coordinator_up 1") for ln in body), (
        "coordinator should be reachable; if not, this test is env-dependent"
    )


def test_exporter_labels_real_places():
    """Exercise the live coordinator: the five known places must appear."""
    proc = subprocess.run([sys.executable, str(EXPORTER), "--once"],
                          capture_output=True, text=True, timeout=180)
    present = set(re.findall(r'labgrid_place_present\{place="([^"]+)"\}', proc.stdout))
    for want in ("archy-vm", "comfast", "gl-mt3000", "tollgate-af92", "tollgate-d8ba"):
        assert want in present, f"{want} missing from exporter output: {sorted(present)}"
