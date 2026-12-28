"""review_loop must not generate cards for a retired project."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import review_loop as rl  # noqa: E402


def test_archived_project_target_is_skipped(monkeypatch):
    monkeypatch.setattr(rl, "_projects", lambda: {
        "projects": {
            "market": {"status": "archived",
                       "boards": ["plebeian-pr-reviews"]},
            "active": {"status": "active", "boards": ["tollgate"]},
        }
    })
    allowed, why = rl.target_gate({
        "review_board": "plebeian-pr-reviews",
        "fix_board": "plebeian-pr-reviews",
    })
    assert not allowed
    assert "project_archived" in why


def test_active_project_target_is_allowed(monkeypatch):
    monkeypatch.setattr(rl, "_projects", lambda: {
        "projects": {"active": {"status": "active", "boards": ["tollgate"]}}
    })
    assert rl.target_gate({"review_board": "tollgate",
                           "fix_board": "tollgate"}) == (True, "ok")
