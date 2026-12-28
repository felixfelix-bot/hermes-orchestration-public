"""Tests for scripts/fleet/review_fix_emit.py (findings -> fix cards)."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "rfe", ROOT / "scripts" / "fleet" / "review_fix_emit.py")
rfe = importlib.util.module_from_spec(spec)
sys.modules["rfe"] = rfe
spec.loader.exec_module(rfe)

FINDINGS = {
    "repo": "tidley/auditable-voting", "board": "auditable-voting", "pr": 28,
    "head": "a3c15ff7", "review_url": "https://github.com/x/pull/28#issuecomment-1",
    "tracks": [
        {"id": "A", "title": "Track A — windowed publication", "branch": "pr/win",
         "assignee": "worker-auditable-voting",
         "findings": [
             {"class": "deterministic", "severity": "block",
              "file": "web/src/x.ts:2244", "test": "t.spec.ts", "summary": "hold path loses ballots"},
             {"class": "decision", "severity": "block", "summary": "printed nsec",
              "options": ["A: keep print", "B: DM credential"]},
         ]},
        {"id": "B", "title": "Track B — F3/F4", "branch": "pr/f34",
         "findings": [{"class": "deterministic", "severity": "risk",
                       "file": "a.rs:1", "summary": "gen codes can't verify"}]},
    ],
}


def test_plan_cards_feature_level_and_decisions():
    cards, decisions = rfe.plan_cards(FINDINGS)
    # one card per track that has deterministic findings — never per finding
    assert len(cards) == 2
    assert cards[0]["idempotency_key"] == "tidley/auditable-voting#28:A"
    assert cards[0]["title"] == "Track A — windowed publication"
    assert cards[0]["assignee"] == "worker-auditable-voting"
    assert "hold path loses ballots" in cards[0]["body"]
    assert "web/src/x.ts:2244" in cards[0]["body"]
    # decision findings do not become cards; they queue
    assert len(decisions) == 1
    assert decisions[0]["summary"] == "printed nsec"
    assert decisions[0]["options"] == ["A: keep print", "B: DM credential"]
    assert decisions[0]["head"] == "a3c15ff7"


def test_track_with_only_decisions_makes_no_card():
    f = {"repo": "r", "pr": 1, "tracks": [
        {"id": "D", "title": "decisions only",
         "findings": [{"class": "decision", "summary": "x", "options": []}]}]}
    cards, decisions = rfe.plan_cards(f)
    assert cards == []
    assert len(decisions) == 1


def test_idempotency_key_stable():
    c1, _ = rfe.plan_cards(FINDINGS)
    c2, _ = rfe.plan_cards(FINDINGS)
    assert [c["idempotency_key"] for c in c1] == [c["idempotency_key"] for c in c2]
