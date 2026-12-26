#!/usr/bin/env python3
"""Retirement guard: tier/review-qwen + worker-reviewer-qwen are GONE.

2026-10-16 (pr/xfamily-openai-fallback, operator decision): the Qwen reviewer
tier was retired. Its single candidate (qwen3.6-35b) was not deliverable, so the
tier only ever produced a starved family and a dead reviewer profile. Replaces
`test_qwen_reviewer_remodel.py` (whose premise — the tier exists — is gone).

`scripts/fleet/qwen36_canary.py` is KEPT as a diagnostic. The `qwen3.6-35b`
and `qwen3.5:397b` benchmark records are retained for provenance.

RED before the removal; GREEN after.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]


def _tiers() -> dict:
    return yaml.safe_load(
        (REPO / "state" / "fleet" / "model_tiers.yaml").read_text()) or {}


def _priority() -> dict:
    return json.loads(
        (REPO / "state" / "fleet" / "review_family_priority.json").read_text())


def _role14() -> str:
    return (REPO / "roles" / "14-reviewer-pool" / "tasks" / "main.yml").read_text()


def _benchmarks() -> dict:
    return yaml.safe_load(
        (REPO / "state" / "fleet" / "model_benchmarks.yaml").read_text()) or {}


# ── retirement ────────────────────────────────────────────────────────────

def test_review_qwen_tier_retired():
    tiers = _tiers().get("tiers") or {}
    assert "tier/review-qwen" not in tiers, (
        "tier/review-qwen must be retired (its single candidate was undeliverable)")


def test_qwen_priority_row_retired():
    rows = _priority()["profiles"]
    assert not any(r["profile"] == "worker-reviewer-qwen" for r in rows), (
        "worker-reviewer-qwen must be removed from review_family_priority.json")


def test_qwen_not_provisioned_or_manifested_in_role14():
    """Role 14 must not CREATE/PIN/MANIFEST qwen. It MAY appear only in an
    explicit retirement cleanup (a `state: absent` removal of a pre-existing,
    now-retired profile — review R2: source absence != node state)."""
    txt = _role14()
    # Strong assertions: no tier pin, not provisioned as a reviewer.
    assert "tier/review-qwen" not in txt, "role 14 must not reference the retired tier"
    assert "worker-reviewer-qwen, model" not in txt, "must not provision qwen"
    # Any remaining mention must be inside the retirement (state: absent) block.
    if "worker-reviewer-qwen" in txt:
        block = txt.split("Remove retired reviewer profile dirs", 1)[-1].split("- name:", 1)[0]
        assert "worker-reviewer-qwen" in block, "qwen mention must be in the retirement block"
        assert "state: absent" in block, (
            "the only role-14 qwen mention must be the retirement cleanup (state: absent)")


def test_qwen_canary_script_retained():
    assert (REPO / "scripts" / "fleet" / "qwen36_canary.py").exists(), (
        "qwen36_canary.py is a diagnostic and must be KEPT")


def test_qwen_family_not_required_in_lane_breadth():
    txt = (REPO / "tests" / "test_review_lane_breadth.py").read_text()
    assert '"alibaba"' not in txt, (
        "alibaba was removed from the REQUIRED reviewer families")


# ── provenance retained ───────────────────────────────────────────────────

def test_dead_id_marked_retired():
    bm = _benchmarks()["models"]
    rec = bm.get("qwen3.5:397b")
    assert rec is not None, "qwen3.5:397b record must be retained (provenance)"
    ev = str(rec.get("evidence", "")).lower()
    assert "retired" in ev or "no-lane" in ev or "503" in ev, (
        "qwen3.5:397b evidence must mark it retired/no-lane")


def test_live_id_benchmark_retained():
    bm = _benchmarks()["models"]
    assert "qwen3.6-35b" in bm, "qwen3.6-35b benchmark record retained for provenance"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("PASS", name)
    print("qwen reviewer retired: OK")
