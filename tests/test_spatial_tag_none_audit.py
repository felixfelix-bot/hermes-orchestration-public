"""Tests for spatial_tag_none_audit — opt-out contradictions on a spatial board.

The gate's trigger predicate (visual_artifact_declared) and the opt-out
(spatial_tag: none) can BOTH be present on one card; the gate fails CLOSED (the
trigger wins), so the card is credited as spatial while claiming not to be. The
audit names those suspects before a human edits anything.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))

import pytest  # noqa: E402

import spatial_tag_none_audit as audit_mod  # noqa: E402
from spatial_tag_none_audit import audit, classify  # noqa: E402

# The parity test REQUIRES the live gate; a repo checkout always has it.
from gate_engine import (  # noqa: E402
    visual_artifact_declared as gate_pred,
    tag_tokens as gate_tag_tokens)

OPTOUT = "spatial_tag: none  # backfill"


# ── trigger / contradiction ─────────────────────────────────────────────────


def test_trigger_tag_plus_optout_is_a_contradiction():
    assert classify("PCB v9 route", f"tags: pcb -- spatial review\n{OPTOUT}") \
        == "contradiction"


def test_visual_artifact_plus_optout_is_a_contradiction():
    body = f"visual_artifact: docs/fab/map.svg\n{OPTOUT}"
    assert classify("ship the board", body) == "contradiction"


def test_unquoted_url_visual_path_does_not_trigger():
    body = f"visual_artifact: http://x/map.png\n{OPTOUT}"
    assert classify("nothing spatial here", body) != "contradiction"


def test_invalid_extension_does_not_trigger():
    body = f"visual_artifact: notes.txt\n{OPTOUT}"
    assert classify("x", body) != "contradiction"


def test_trailing_separator_visual_path_does_not_trigger():
    body = f"visual_artifact: docs/fab/\n{OPTOUT}"
    assert classify("x", body) != "contradiction"


@pytest.mark.parametrize("ext", [".png", ".SVG", ".kicad_pcb", ".gbr", ".step"])
def test_valid_visual_extensions_trigger(ext):
    body = f"visual_artifact: out/render{ext}\n{OPTOUT}"
    assert classify("x", body) == "contradiction"


def test_result_only_optout_is_audited():
    # declaration_text = body + result; an opt-out recorded in the result is
    # still an opt-out, and with a trigger it is a contradiction
    assert classify("x", "tags: pcb", f"{OPTOUT}") == "contradiction"
    assert classify("x", "admin note", f"{OPTOUT} — administrative task") \
        == "unverified"


def test_result_text_also_counts_for_the_trigger():
    # declaration_text = body + result, exactly like the gate
    assert classify("x", f"tags: pcb\n{OPTOUT}", result="done") == "contradiction"
    assert classify("x", f"{OPTOUT}", result="visual_artifact: out/render.png") \
        == "contradiction"


# ── geometry buckets ────────────────────────────────────────────────────────


def test_hard_geometry_does_not_need_a_board_word():
    body = f"regenerate gerbers and run the netlist pass\n{OPTOUT}"
    assert classify("export the fab pack", body) == "hard-geometry"


def test_hard_geometry_covers_netlist_and_drc():
    assert classify("x", f"emit the netlist\n{OPTOUT}") == "hard-geometry"
    # ambiguous tokens upgrade only next to STRICTLY pcb-specific context;
    # generic English words ("board", "routes") never upgrade them
    assert classify("x", f"run DRC on the pcb\n{OPTOUT}") == "hard-geometry"
    assert classify("x", f"run DRC on the board\n{OPTOUT}") == "soft-geometry"
    assert classify("x", f"run the DRC\n{OPTOUT}") == "unverified"


@pytest.mark.parametrize("filename", [
    "sensor.gbr", "out/routed.kicad_pcb", "hub_board_diy.kicad_pro",
    "rules.dru", "fab.gbrjob", "lib.lbr", "v1_fast_routed.kicad_pcb",
    "trap.kicad_dru", "route.dsn", "route.ses",
])
def test_board_format_filenames_are_hard_geometry(filename):
    assert classify("x", f"check {filename} after the edit\n{OPTOUT}") \
        == "hard-geometry"


@pytest.mark.parametrize("filename", [
    "sensor.gbr.txt", "notes.kicad_pcb.txt", "board.dru.bak", "x.gbr-old",
])
def test_compound_filenames_whose_final_extension_is_not_board_are_not_hard(filename):
    # a board-format PREFIX must never manufacture evidence: the FINAL
    # extension decides
    assert classify("x", f"read {filename} after the edit\n{OPTOUT}") \
        != "hard-geometry"


def test_unicode_suffix_cannot_be_truncated_into_board_extension():
    # the complete filename run is consumed: 备份 (backup) is the real final
    # extension, not gbr
    assert classify("x", f"read sensor.gbr.备份 now\n{OPTOUT}") != "hard-geometry"


def test_combining_marks_cannot_truncate_a_filename():
    # sensor.gbr + U+0301 COMBINING ACUTE + .txt: the COMPLETE run is one
    # filename whose final extension is .txt
    assert classify("x", "read sensor.gbr\u0301.txt now\n" + OPTOUT) \
        != "hard-geometry"


def test_trailing_sentence_dot_does_not_hide_a_board_filename():
    assert classify("x", f"export sensor.gbr.\n{OPTOUT}") == "hard-geometry"


def test_filename_stripping_cannot_fuse_words_into_phrases():
    # stripping must leave a barrier, not a space: 'drill notes.txt files'
    # must NOT become the hard phrase 'drill files'
    assert classify("Safety", f"Archive fire drill notes.txt files\n{OPTOUT}") \
        != "hard-geometry"


def test_words_inside_compound_filenames_never_upgrade_ambiguous_tokens():
    # 'drill' + 'kicad_pcb' hide inside drill.kicad_pcb.txt — no hard evidence
    assert classify("x", f"read drill.kicad_pcb.txt now\n{OPTOUT}") \
        != "hard-geometry"


def test_fire_drill_files_are_not_hard_without_pcb_context():
    assert classify("Safety", f"Archive fire drill files\n{OPTOUT}") \
        != "hard-geometry"
    # but a real drill file next to PCB vocabulary still upgrades
    assert classify("x", f"check the drill file against the pcb\n{OPTOUT}") \
        == "hard-geometry"


def test_plumbing_prose_is_never_hard():
    assert classify("Plumbing maintenance",
                    f"drill holes and solder copper plumbing fittings\n{OPTOUT}") \
        != "hard-geometry"


def test_ambiguous_upgrade_requires_same_line_context():
    # same line -> hard
    assert classify("x", f"run DRC on the pcb\n{OPTOUT}") == "hard-geometry"
    # different lines -> mentions never combine into evidence
    body = f"update the BOM list for marketing\n\nlater: check the pcb silkscreen\n{OPTOUT}"
    assert classify("x", body) != "hard-geometry"


def test_plain_filenames_without_board_extensions_are_not_hard():
    assert classify("x", f"read notes.txt\n{OPTOUT}") == "unverified"
    assert classify("x", f"see output.json\n{OPTOUT}") == "unverified"


def test_homonyms_do_not_manufacture_hard_geometry_evidence():
    # "onboarding" != board; "carbon footprint" is an idiom; "fire drill" is
    # not a drill file. None may upgrade itself via its own homonym context.
    for title, body in [
        ("People ops note", f"document onboarding and carbon footprint\n{OPTOUT}"),
        ("Safety drill", f"schedule the fire drill\n{OPTOUT}"),
        ("Ops BOM note", f"update BOM notes about carbon footprint\n{OPTOUT}"),
        ("Routing", f"report routing via email\n{OPTOUT}"),
    ]:
        assert classify(title, body) != "hard-geometry", (title, body)


def test_homonyms_with_generic_context_never_become_hard():
    # generic English context (evacuation routes, board of directors) must
    # not upgrade ambiguous homonyms to hard-geometry
    assert classify("Safety", f"Document fire drill evacuation routes\n{OPTOUT}") \
        != "hard-geometry"
    assert classify("Safety", f"fire drill for the board of directors\n{OPTOUT}") \
        != "hard-geometry"
    assert classify("Ops", f"product placement for the BOM launch\n{OPTOUT}") \
        != "hard-geometry"
    # 'layers'/'copper' are generic English too (management layers, plumbing)
    assert classify("Safety", f"fire drill training for all layers of management\n{OPTOUT}") \
        != "hard-geometry"
    assert classify("Ops", f"BOM for copper plumbing fittings\n{OPTOUT}") \
        != "hard-geometry"


def test_footprints_alone_are_not_evidence_but_board_context_upgrades_soft():
    assert classify("x", f"place 39 footprints\n{OPTOUT}") == "unverified"
    assert classify("x", f"place 39 footprints on the board\n{OPTOUT}") \
        == "soft-geometry"


def test_soft_geometry_is_word_boundary_matched():
    assert classify("x", f"plant a tree planting day\n{OPTOUT}") == "unverified"
    assert classify("x", f"describe the enclosure shape\n{OPTOUT}") == "soft-geometry"


def test_plain_prose_board_word_is_soft():
    body = f"explain how the board team works\n{OPTOUT}"
    assert classify("write a strategy note", body) == "soft-geometry"


# ── precedence ──────────────────────────────────────────────────────────────


def test_contradiction_beats_hard_geometry():
    body = f"tags: pcb\ngerber export\n{OPTOUT}"
    assert classify("x", body) == "contradiction"


def test_hard_geometry_beats_soft():
    body = f"lay out the board and export the netlist\n{OPTOUT}"
    assert classify("x", body) == "hard-geometry"


# ── non-spatial boundaries ───────────────────────────────────────────────────


def test_genuine_non_spatial_optout_is_unverified_not_certified():
    body = f"reply to oltaco on PR #2739 about review items\n{OPTOUT}"
    # No evidence found: honest bucket is `unverified`, never "correct".
    assert classify("Reply to oltaco", body) == "unverified"


def test_card_without_an_optout_is_not_audited():
    assert classify("PCB v9 route", "tags: pcb\nno spatial decision") == "no-optout"


# ── malformed input ──────────────────────────────────────────────────────────


def test_none_and_non_string_fields_do_not_raise():
    assert classify(None, None) == "no-optout"
    assert classify("x", 123) == "no-optout"
    # non-dict rows are skipped; a dict with no opt-out is a `no-optout`
    assert audit([None, 42, {"title": None, "body": None}])["no-optout"] == 1
    assert audit(None)["no-optout"] == 0
    assert audit(123)["no-optout"] == 0  # non-iterable, never raises


# ── gate parity (non-circular: the live gate is invoked independently) ───────


PARITY_CORPUS = [
    ("x", f"tags: pcb\n{OPTOUT}", ""),
    ("x", f"tags: pcb, fab -- hub board\n{OPTOUT}", ""),
    ("x", f"visual_artifact: docs/fab/map.svg\n{OPTOUT}", ""),
    ("x", f"visual_artifact: http://x/map.png\n{OPTOUT}", ""),
    ("x", f"visual_artifact: notes.txt\n{OPTOUT}", ""),
    ("x", f"visual_artifact: docs/fab/\n{OPTOUT}", ""),
    ("x", f"tags: UI, frontend\n{OPTOUT}", ""),
    ("x", f"tags: schematic, fab\n{OPTOUT}", ""),
    ("x", f"no marker here\n{OPTOUT}", ""),
    ("x", f"{OPTOUT}", "visual_artifact: out/render.png"),
]


def test_parity_with_the_gate_predicate():
    """classify(contradiction) must equal the LIVE gate on the same inputs.

    The gate is invoked the way `evaluate_task` invokes it: tags extracted by
    the gate's own `tag_tokens` from the declaration text (body + result),
    then `visual_artifact_declared(declaration, tags)`.
    """
    from gate_engine import known_tags
    known = set(known_tags())
    for title, body, result in PARITY_CORPUS:
        declaration = f"{body}\n{result}"
        gate_says = gate_pred(declaration, gate_tag_tokens(declaration, known))
        assert (classify(title, body, result) == "contradiction") == gate_says, \
            (title, body, result)


def test_fallback_detects_triggers_when_the_gate_is_unavailable(monkeypatch):
    """The fallback must still find contradictions — never silently blind."""
    monkeypatch.setattr(audit_mod, "_GATE", False)
    monkeypatch.setattr(audit_mod, "_known_tags_cache", None)
    assert classify("x", f"tags: pcb\n{OPTOUT}") == "contradiction"
    assert classify("x", f"visual_artifact: out/map.svg\n{OPTOUT}") \
        == "contradiction"
    out = audit([{"id": "t1", "title": "x", "body": f"tags: pcb\n{OPTOUT}"}])
    assert out["gate_available"] is False
    assert out["contradiction"][0]["id"] == "t1"


# ── aggregation ──────────────────────────────────────────────────────────────


def test_audit_aggregates_by_class():
    rows = [
        {"id": "t1", "status": "todo", "assignee": "worker-pcb",
         "title": "PCB route", "body": f"tags: pcb\n{OPTOUT}"},
        {"id": "t2", "status": "todo", "assignee": "worker-base",
         "title": "Reply to reviewer",
         "body": f"reply about PR review items\n{OPTOUT}"},
        {"id": "t3", "status": "blocked", "assignee": "worker-balloon",
         "title": "regenerate gerbers", "body": f"exp gerbers + netlist\n{OPTOUT}"},
        {"id": "t4", "status": "todo", "assignee": "x",
         "title": "board team strategy", "body": f"board overview\n{OPTOUT}"},
    ]
    out = audit(rows)
    assert out["gate_available"] is True
    assert [c["id"] for c in out["contradiction"]] == ["t1"]
    assert [c["id"] for c in out["hard-geometry"]] == ["t3"]
    assert [c["id"] for c in out["soft-geometry"]] == ["t4"]
    assert [c["id"] for c in out["unverified"]] == ["t2"]
    assert out["no-optout"] == 0