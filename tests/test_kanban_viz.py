#!/usr/bin/env python3
"""Tests for kanban_viz.build_series (log burn-up + stalled-pool split)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
spec = importlib.util.spec_from_file_location("kanban_viz", HERE / "kanban_viz.py")
kv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kv)

DAY = kv.DAY_S


def _task(status, created, finished=None, started=None, tid="t"):
    return {"board": "b", "id": tid, "status": status, "created_at": created,
            "started_at": started, "completed_at": finished, "updated_at": finished}


def test_series_and_gap():
    d0 = 1_700_000_000 // DAY * DAY
    days = [d0, d0 + DAY, d0 + 2 * DAY, d0 + 3 * DAY]
    tasks = [
        _task("done", d0, finished=d0 + DAY, tid="a"),         # done day1
        _task("done", d0, finished=d0 + 3 * DAY, tid="b"),     # done day3
        _task("blocked", d0, tid="c"),                         # stalled
        _task("triage", d0 + DAY, tid="d"),                    # stalled
        _task("todo", d0, tid="e"),                            # queued
        _task("archived", d0, tid="f"),                        # excluded
    ]
    s = kv.build_series(tasks, days)
    assert int(s["created"][-1]) == 5          # archived excluded
    assert int(s["completed"][-1]) == 2
    assert int(s["open"][-1]) == 3             # c,d,e
    assert int(s["blocked"][-1]) == 1
    assert int(s["triage"][-1]) == 1
    # gap == created - completed == open (within-window tasks)
    assert int(s["created"][-1] - s["completed"][-1]) == int(s["open"][-1])


def test_archived_leaves_both_lines():
    d0 = 1_700_000_000 // DAY * DAY
    days = [d0, d0 + DAY]
    with_arch = kv.build_series([_task("done", d0, finished=d0, tid="a"),
                                 _task("archived", d0, tid="b")], days)
    without = kv.build_series([_task("done", d0, finished=d0, tid="a")], days)
    assert int(with_arch["created"][-1]) == int(without["created"][-1]) == 1


def test_log_default_flag():
    # render_burnup defaults to a log y-axis, with --linear to opt out
    import inspect
    sig = inspect.signature(kv.render_burnup)
    assert sig.parameters["log_y"].default is True
    assert inspect.signature(kv.render_all).parameters["log_y"].default is True


if __name__ == "__main__":
    test_series_and_gap()
    test_archived_leaves_both_lines()
    test_log_default_flag()
    print("ALL PASS")
