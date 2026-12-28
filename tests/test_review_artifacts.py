#!/usr/bin/env python3
"""Unit tests for review_fetch/review_persist (§20). Run:
  python3 -m pytest tests/test_review_artifacts.py -q
"""
from __future__ import annotations
import importlib.util, sqlite3
from pathlib import Path

HERE = Path(__file__).resolve().parent

def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE.parent/"scripts"/"fleet"/f"{name}.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m

rf = _load("review_fetch")
rp = _load("review_persist")

def _board(tmp: Path):
    board = tmp/"kanban"/"boards"/"b1"; board.mkdir(parents=True)
    db = sqlite3.connect(board/"kanban.db")
    db.execute("CREATE TABLE tasks (id TEXT, title TEXT, status TEXT, completed_at REAL, created_at REAL)")
    db.execute("CREATE TABLE task_comments (task_id TEXT, author TEXT, body TEXT, created_at REAL)")
    db.execute("INSERT INTO tasks VALUES ('t_x','Review PR','done',1,1)")
    db.execute("INSERT INTO task_comments VALUES ('t_x','worker-reviewer-kimi',?,1)",
               ("VERDICT: APPROVED\nreviewer_model: kimi-k3\nleak " + ("nsec1" + "a" * 50),))
    db.commit(); db.close()
    return board

def test_fetch_and_redaction(tmp_path, monkeypatch):
    _board(tmp_path)
    monkeypatch.setattr(rf, "BOARDS", tmp_path/"kanban"/"boards")
    monkeypatch.setattr(rp, "BOARDS", tmp_path/"kanban"/"boards")
    monkeypatch.setattr(rp, "REPORTS", tmp_path/"reports")
    text, source, _ = rf.fetch("t_x", "b1")
    assert source == "db-comment" and "APPROVED" in text and len(text) > 50
    res = rp.persist("b1", "t_x", tmp_path)
    assert res["written"]
    red = (tmp_path/"state"/"reviews"/"b1-t_x.md").read_text()
    assert "nsec1" not in red and "REDACTED" in red
    assert "nsec1" in (tmp_path/"reports"/"b1-t_x.md").read_text()

if __name__ == "__main__":
    import sys, tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                import tempfile as _t
                with _t.TemporaryDirectory() as d:
                    class MP:
                        def setattr(self,o,n,v): setattr(o,n,v)
                    fn(Path(d), MP())
                print("PASS", name)
            except Exception as exc:
                failed += 1; print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
