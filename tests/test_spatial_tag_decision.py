#!/usr/bin/env python3
"""RED-first contract: the `spatial_tag_decision` gate (2026-10-16).

On the fleet's spatial boards (balloon, esp32-balloon-integration, proteomics)
the manager MUST make the spatial-review tag decision explicit: either a
spatial/board trigger declaration (a trigger tag or a `visual_artifact:` line)
OR a reasoned `spatial_tag: none` opt-out. Missing both FAILS CLOSED with a
named reason. The gate is inert on every other board.

Loads the REPO gate_engine (source of truth), like tests/test_gate_delivery.py.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts" / "governance"))

import gate_engine as ge  # noqa: E402


def _gates() -> dict:
    return {
        "default_tier": "code",
        "tiers": {
            "code": {"enforce": "block", "require": ["spatial_tag_decision"]},
        },
        "tag_tiers": {"pcb": "code", "schematic": "code", "visual": "code"},
        "spatial_decision_boards": ["balloon", "esp32-balloon-integration", "proteomics"],
        "families": {"gpt-6-astra": "openai"},
    }


def _eval(text: str, tags: list[str] | None, board: str) -> dict:
    g = _gates()
    required = board in ge.spatial_decision_boards(g)
    decided = ge.spatial_tag_decided(text, tags, g)
    return ge.evaluate("code", text, "author/model-x", g,
                       spatial_decision_required=required,
                       spatial_tag_decided=decided,
                       board=board, task_id="t_test")


def test_spatial_boards_are_config_declared():
    assert ge.spatial_decision_boards(_gates()) == {
        "balloon", "esp32-balloon-integration", "proteomics"}


def test_untagged_spatial_card_blocks():
    res = _eval("do the thing, no tag, no opt-out", None, "balloon")
    assert "spatial_tag_decision" in res["missing"], res
    assert res["verdict"] == "block"


def test_trigger_tag_passes():
    res = _eval("fab the board", ["pcb"], "balloon")
    assert "spatial_tag_decision" not in res["missing"], res


def test_visual_artifact_line_passes():
    res = _eval("rendered the board\nvisual_artifact: out/kicad_pcb.png", None,
                "proteomics")
    assert "spatial_tag_decision" not in res["missing"], res


def test_explicit_reasoned_opt_out_passes():
    res = _eval("pip install docs cleanup\nspatial_tag: none", None, "proteomics")
    assert "spatial_tag_decision" not in res["missing"], res


def test_non_spatial_board_is_inert():
    # A card on an unrelated board never even enables the gate.
    res = _eval("no tag, no opt-out", None, "tollgate-installer")
    assert "spatial_tag_decision" not in res["missing"], res


def test_fenced_optout_does_not_count():
    # A quoted `spatial_tag: none` inside a code fence must not opt out (same
    # fence-stripping discipline as tag declarations).
    res = _eval("```\nspatial_tag: none\n```", None, "balloon")
    assert "spatial_tag_decision" in res["missing"], res


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn(); print("PASS", name)
    print("spatial_tag_decision: OK")
