#!/usr/bin/env python3
"""Consultant ADR-governance preamble (idempotent)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

FLEET = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))

import consultant_adr_guard as g  # noqa: E402


def test_matches():
    assert g.matches("resource-remediation-consultant")
    assert g.matches("pricing-profitability-review")
    assert g.matches("plebeian-pr-review-autodispatch")
    assert not g.matches("kanban-hourly-overview")


def test_apply_preamble_prepends_once():
    out = g.apply_preamble("Do the thing.")
    assert out.startswith(g.MARKER)
    assert out.count(g.MARKER) == 1
    assert "Do the thing." in out
    # idempotent
    assert g.apply_preamble(out) == out


def test_apply_preamble_updates_existing():
    old = g.MARKER + "\nOLD BODY\n\nKeep me."
    out = g.apply_preamble(old)
    assert out.count(g.MARKER) == 1
    assert "Keep me." in out
    assert "OLD BODY" not in out


def test_run_dry_then_apply(tmp_path):
    p = tmp_path / "jobs.json"
    p.write_text(json.dumps({"jobs": [
        {"name": "resource-remediation-consultant", "prompt": "Do X."},
        {"name": "unrelated-job", "prompt": "Do Y."},
    ]}))
    rep = g.run(p, apply=False)
    assert "resource-remediation-consultant" in rep["matched_changed"]
    assert "unrelated-job" not in rep["matched_changed"]
    assert json.loads(p.read_text())["jobs"][0]["prompt"] == "Do X."  # unchanged
    rep2 = g.run(p, apply=True)
    assert rep2["applied"] is True
    doc = json.loads(p.read_text())
    assert doc["jobs"][0]["prompt"].startswith(g.MARKER)
    assert doc["jobs"][1]["prompt"] == "Do Y."
