#!/usr/bin/env python3
"""Tests for scripts/fleet/context_budget_report.py."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent
MOD = HERE / "context_budget_report.py"


def _load():
    spec = importlib.util.spec_from_file_location("ctx_budget_mod", MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cb = _load()

PROMPT = {
    "system_prompt": {"chars": 4000},
    "skills_index": {"chars": 2000},
    "tools": {"json_bytes": 4000},
}


def test_fixed_overhead_tokens_split():
    o = cb.fixed_overhead_tokens(PROMPT)
    assert o["system_prompt"] == 1000
    assert o["skills_index"] == 500          # subset of system_prompt, not additive
    assert o["tools"] == 1000
    assert o["total"] == 2000                # system_prompt + tools only


def _db(tmp_path: Path, rows):
    p = tmp_path / "u.db"
    con = sqlite3.connect(p)
    con.execute("create table api_calls (ts real, prompt_tokens int, completion_tokens int, total_tokens int)")
    con.executemany("insert into api_calls values (?,?,?,?)", rows)
    con.commit()
    con.close()
    return p


def test_usage_window_filters_and_sums(tmp_path: Path):
    now = 1_000_000.0
    rows = [
        (now - 100, 1000, 10, 1010),        # inside
        (now - 2000, 500, 5, 505),          # inside
        (now - 3 * 86400, 99999, 1, 100000) # outside 2d window
    ]
    u = cb.usage_window(str(_db(tmp_path, rows)), 2.0, now=now)
    assert u["calls"] == 2
    assert u["prompt_tokens"] == 1500
    assert u["avg_prompt_tokens"] == 750.0


def test_build_report_projection(tmp_path: Path):
    now = 1_000_000.0
    u = cb.usage_window(str(_db(tmp_path, [(now - 10, 10000, 0, 10000)])), 1.0, now=now)
    rep = cb.build_report(["manager"], u, 50.0, prompt_jsons={"manager": PROMPT})
    assert rep["avg_fixed_overhead_tokens"]["total"] == 2000
    # 50% of 2000 tokens * 1 call
    assert rep["projected_saved_prompt_tokens"] == 1000.0
    assert rep["overhead_share_of_avg_prompt"] == 2000 / 10000


if __name__ == "__main__":
    import sys
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"] + sys.argv[1:]))
