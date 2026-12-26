"""tier_backfill must not re-announce the same candidates every run.

2026-10-21: the operator received the identical [candidate] list week after week. The
script was stateless: every blocked code-tier card with an empty result was re-reported
forever, including cards blocked for REAL external reasons (node-b exec shim, scrub
dependency) that never change. 1,176 candidates were being re-listed every Wednesday.

Pinned behaviour:
  * first sight of a card -> printed as [candidate]
  * repeat sight -> counted, NOT printed
  * --all -> full listing (old behaviour)
  * --forget -> state cleared, everything new again
  * state is a courtesy: corruption never fails the report
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = Path(os.environ.get(
    "TIER_BACKFILL_SRC", HERE.parent / "scripts" / "governance" / "tier_backfill.py"))


def _load(tmp_path, rows):
    """Load the module under test with a fresh state file."""
    os.environ["TIER_BACKFILL_STATE"] = str(tmp_path / "tb_state.json")
    spec = importlib.util.spec_from_file_location("tb_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tb_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def _rows():
    return [{"board": "admin", "id": "t_x1", "title": "stuck behind external dep",
             "tier": "code", "suggested": "recon|docs", "why": "..."}]


def test_first_run_announces_second_run_is_silent(tmp_path, capsys):
    mod = _load(tmp_path, None)
    state = mod._load_state()
    new, seen = mod._filter_new(_rows(), state)
    assert len(new) == 1 and not seen
    new2, seen2 = mod._filter_new(_rows(), state)
    assert not new2 and len(seen2) == 1, "the same card re-announced on the second run"
    assert state["admin/t_x1"]["announces"] == 2


def test_forget_resets_everything(tmp_path):
    mod = _load(tmp_path, None)
    state = mod._load_state()
    mod._filter_new(_rows(), state)
    state.clear()
    new, _ = mod._filter_new(_rows(), state)
    assert len(new) == 1, "after --forget the card reports as new again"


def test_corrupt_state_never_breaks_the_report(tmp_path):
    (tmp_path / "tb_state.json").write_text("not json{")
    os.environ["TIER_BACKFILL_STATE"] = str(tmp_path / "tb_state.json")
    spec = importlib.util.spec_from_file_location("tb_corrupt", SRC)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tb_corrupt"] = mod
    spec.loader.exec_module(mod)
    assert mod._load_state() == {}, "corrupt state must degrade to empty, not raise"


def test_state_file_records_announce_counts(tmp_path):
    mod = _load(tmp_path, None)
    state = mod._load_state()
    for _ in range(3):
        mod._filter_new(_rows(), state)
    ent = state["admin/t_x1"]
    assert ent["announces"] == 3 and ent["first"] > 0
    mod._save_state(state)
    back = json.loads((tmp_path / "tb_state.json").read_text())
    assert back["admin/t_x1"]["announces"] == 3