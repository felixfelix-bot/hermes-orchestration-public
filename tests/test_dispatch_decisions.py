#!/usr/bin/env python3
"""Tests for the dispatch decision audit/shadow report (WS3)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "engine" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
import dispatch_decisions as dd  # noqa: E402


def test_log_and_summarize(tmp_path):
    db = tmp_path / "usage.db"
    assert dd.log_dispatch_decision(
        board="b", task_id="t1", task_type="coding", task_class="coding",
        priority="8", urgency="now", can_dispatch=True, reason="ok",
        chosen_model="deepseek/flash", chosen_lane="deepseek",
        effective_price=0.1, ceiling=0.5, candidate_set=["a", "b"],
        classification_source="cache", forecast_hours={"ours": 3},
        db_path=db, now=1000)
    assert dd.log_dispatch_decision(
        board="b", task_id="t2", task_type="docs", task_class="docs",
        priority="2", urgency="defer", can_dispatch=False, reason="price",
        chosen_model=None, chosen_lane=None, effective_price=0.9,
        ceiling=0.05, candidate_set=["a"], classification_source="task_type_map",
        db_path=db, now=1010)
    rep = dd.summarize(db_path=db, hours=1, now=1100)
    assert rep["total"] == 2
    assert rep["allow"] == 1 and rep["hold"] == 1
    assert rep["cache_hits"] == 1 and rep["fallbacks"] == 1
    assert rep["cache_hit_rate"] == 0.5
    assert rep["by_class"]["coding"]["allow"] == 1
    assert rep["by_class"]["docs"]["hold"] == 1
    assert rep["avg_candidates"] == 1.5


def test_missing_db_returns_zeroes(tmp_path):
    rep = dd.summarize(db_path=tmp_path / "missing.db", hours=24)
    assert rep["total"] == 0 and rep["cache_hit_rate"] == 0.0


def test_log_is_fail_soft_on_bad_path(tmp_path):
    d = tmp_path / "not-a-db"
    d.mkdir()
    assert dd.log_dispatch_decision(task_id="t", db_path=d) is False
