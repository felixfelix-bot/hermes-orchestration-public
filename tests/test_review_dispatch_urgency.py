#!/usr/bin/env python3
"""Reviews dispatch at urgency=now (2026-10-15 operator decision).

Reviews land IN-FLIGHT work, so they run in the `urgent` dispatch bucket
($0.70/M ceiling, state/fleet/dispatch_budget.yaml) rather than `soon`
($0.50/M) — the ceiling that starved the genuine cross-family reviewer lanes
(measured: GLM's cheapest deliverable lane at $0.5782/M was blocked).
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_plebeian_enqueue_cards_are_urgent_now():
    src = (ROOT / "state/manager/scripts/plebeian-review-enqueue.py").read_text()
    assert '"--urgency", "now"' in src, "review fix cards must dispatch at now"
    assert '"--urgency", "soon"' not in src, "the starved `soon` ceiling is gone"


def test_dispatch_granularity_defaults_to_now():
    doc = json.loads((ROOT / "state/fleet/dispatch_granularity.json").read_text())
    assert doc["default_urgency"] == "now"


def test_urgent_bucket_ceiling_admits_glm_lane():
    import yaml
    doc = yaml.safe_load((ROOT / "state/fleet/dispatch_budget.yaml").read_text())
    ceiling = float((doc.get("ceiling_per_m") or {})["urgent"])
    # measured GLM lane price that the `soon` ($0.50) ceiling blocked
    assert ceiling >= 0.5782, ceiling
    assert float((doc.get("ceiling_per_m") or {})["soon"]) < 0.5782


if __name__ == "__main__":
    test_plebeian_enqueue_cards_are_urgent_now()
    test_dispatch_granularity_defaults_to_now()
    test_urgent_bucket_ceiling_admits_glm_lane()
    print("review dispatch urgency: OK")
