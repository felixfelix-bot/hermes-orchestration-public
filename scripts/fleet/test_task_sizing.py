#!/usr/bin/env python3
"""Unit tests for task_sizing (advisory turn estimate).

Run: python3 scripts/fleet/test_task_sizing.py
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ts = _load("task_sizing")


def test_classify():
    assert ts.classify("Review PR #12", "post findings") == "review"
    assert ts.classify("Investigate latency", "measure and scan") == "research"
    assert ts.classify("Update README", "document the change") == "doc"
    assert ts.classify("Fix crash", "edit src/a.py") == "coding"


def test_estimate_files_and_tests():
    body = "Touch src/a.py, src/b.ts and src/a.py again. Add tests/test_a.py."
    assert ts.estimate_files(body) == 3
    assert ts.estimate_tests(body) == 1


def test_required_turns_formula():
    # coding base 60 + 3*2 + 2*1 + 15
    assert ts.required_turns("coding", 2, 1) == 60 + 6 + 2 + 15
    assert ts.required_turns("doc", 0, 0) == 25 + 15


def test_assess_over_and_under():
    body = "edit " + ", ".join(f"src/f{i}.py" for i in range(20))
    over = ts.assess("Fix X", body, cap=120)
    assert over["over"] is True and over["headroom"] < 0
    under = ts.assess("Fix X", "edit src/a.py", cap=120)
    assert under["over"] is False and under["headroom"] > 0
    nocap = ts.assess("Fix X", "edit src/a.py", cap=None)
    assert nocap["over"] is False and nocap["headroom"] is None


def test_profile_cap(tmp_path=None):
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / "worker-x"
        d.mkdir(parents=True)
        (d / "config.yaml").write_text("model:\n  default: t\nagent:\n  max_turns: 160\n")
        assert ts.profile_cap("worker-x", Path(td)) == 160
        assert ts.profile_cap("missing", Path(td)) is None


def test_load_task(tmp_path=None):
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        b = Path(td) / "board1"
        b.mkdir(parents=True)
        con = sqlite3.connect(b / "kanban.db")
        con.execute("CREATE TABLE tasks (id TEXT, title TEXT, body TEXT, assignee TEXT)")
        con.execute("INSERT INTO tasks VALUES ('t1','Fix','edit src/a.py','worker-x')")
        con.commit(); con.close()
        t = ts.load_task("board1", "t1", Path(td))
        assert t and t["assignee"] == "worker-x" and t["title"] == "Fix"
        assert ts.load_task("board1", "nope", Path(td)) is None


if __name__ == "__main__":
    import sys
    import tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if fn.__code__.co_argcount:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
