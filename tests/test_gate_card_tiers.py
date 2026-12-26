"""card_tiers: a per-card tier override — the precise fix for misclassified recon cards.

A card like "Probe hermes kanban CLI flags" on a code board is read-only recon; the code
tier demands ci_evidence/cold-review it can never produce, and gate_tick blocks it forever
(408 such cards, 252 untouched >30d). Board-wide re-tiering is too blunt — those boards
also carry real code work. A per-card override in the gates spec is the minimal mechanism:

  resolution order: card_tiers["board:task_id"] -> board_tiers[board] -> tag_tiers ->
  default_tier

An undefined tier name in card_tiers is IGNORED (falls through) exactly like board_tiers
(D-165 hardening) so a typo can never resolve to an empty tier.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts" / "governance"))
import gate_engine as ge  # noqa: E402


GATES = {
    "tiers": {"code": {}, "docs": {}},
    "default_tier": "code",
    "board_tiers": {"meshcore": "code"},
    "card_tiers": {
        "house-keeping:t_0d9c7e51": "docs",   # KEY FORMAT IS "board:task_id"
        "admin:t_9301f6f9": "recon-typo",     # not a defined tier -> must be IGNORED
    },
}


def test_card_override_wins_over_board_and_default():
    assert ge.classify_tier("house-keeping", [], GATES, task_id="t_0d9c7e51") == "docs"


def test_card_override_ignored_when_tier_undefined():
    # "recon-typo" is not in tiers -> fall through to board/default, never empty
    assert ge.classify_tier("admin", [], GATES, task_id="t_9301f6f9") == "code"


def test_board_still_wins_when_no_card_entry():
    # default is code; a board override must win over DEFAULT (not just echo it)
    G_DEFAULT_DOCS = {"tiers": {"code": {}, "docs": {}}, "default_tier": "code",
                      "board_tiers": {"meshcore": "docs"}}
    assert ge.classify_tier("meshcore", [], G_DEFAULT_DOCS) == "docs"
    G_NO_BOARD = {"tiers": {"code": {}, "docs": {}}, "default_tier": "code"}
    assert ge.classify_tier("meshcore", [], G_NO_BOARD) == "code"


def test_card_key_requires_board_prefix():
    # a bare task id key must NOT match (cross-board collision)
    G = {"tiers": {"code": {}, "docs": {}}, "default_tier": "code",
         "card_tiers": {"t_0d9c7e51": "docs"}}
    assert ge.classify_tier("anyboard", [], G) == "code"


def test_evaluate_task_uses_card_tier(tmp_path, monkeypatch):
    """The gating path must respect the override, not just the classifier."""
    board_dir = tmp_path / "testboard"
    board_dir.mkdir()
    con = sqlite3.connect(board_dir / "kanban.db")
    con.execute("create table tasks (id text, title text, body text, result text, "
                "status text, assignee text, created_at text, completed_at text, "
                "updated_at text)")
    con.execute("insert into tasks values ('t_1','probe','go probe','', 'done', "
                "'worker-base', '1790000000', NULL, NULL)")
    con.commit()
    con.close()
    monkeypatch.setattr(ge, "BOARDS", tmp_path, raising=False)
    G = dict(GATES, card_tiers={"testboard:t_1": "docs"})
    out = ge.evaluate_task("testboard", "t_1", gates=G)
    assert out.get("tier") == "docs", f"evaluate_task ignored card_tiers: {out.get('tier')}"

def test_tier_backfill_passes_task_id(tmp_path):
    """Cold-review finding: tier_backfill.scan must pass task_id or card_tiers overrides
    are silently bypassed and the report diverges from live gating."""
    import re as _re
    src = (HERE.parent / "scripts" / "governance" / "tier_backfill.py").read_text()
    m = _re.search(r"ge\.classify_tier\((.*?)\)", src, _re.S)
    assert m, "classify_tier call not found in tier_backfill"
    assert "task_id" in m.group(1), (
        f"tier_backfill calls classify_tier without task_id — card overrides bypassed: {m.group(1)}")
