"""blocked_recheck: a completion-pending card is released to done when its gate passes."""
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import blocked_recheck as br  # noqa: E402
import gate_engine as ge  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, title text, status text, block_kind text,
                    result text, completed_at integer);
create table task_comments (task_id text, author text, body text, created_at integer);
"""


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    db = boards / "b" / "kanban.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    c.execute("insert into tasks (id,title,status,block_kind,completed_at) "
              "values ('t1','x','blocked','completion',?)", (int(time.time()),))
    c.commit(); c.close()
    return boards, db


def test_released_when_gates_pass(tmp_path, monkeypatch):
    boards, db = _mk(tmp_path)
    monkeypatch.setattr(br.ge, "BOARDS", boards)
    monkeypatch.setattr(br.ge, "evaluate_task",
                        lambda board, tid, gates: {"verdict": "pass"})
    rel = br.recheck([], gates={}, report=False)
    assert len(rel) == 1 and rel[0]["id"] == "t1"
    c = sqlite3.connect(db)
    st, bk = c.execute("select status, block_kind from tasks where id='t1'").fetchone()
    c.close()
    assert st == "done" and bk is None


def test_left_alone_when_still_failing(tmp_path, monkeypatch):
    boards, db = _mk(tmp_path)
    monkeypatch.setattr(br.ge, "BOARDS", boards)
    monkeypatch.setattr(br.ge, "evaluate_task",
                        lambda board, tid, gates: {"verdict": "block",
                                                   "missing": ["cold_cross_family_review"]})
    rel = br.recheck([], gates={}, report=False)
    assert rel == []
    c = sqlite3.connect(db)
    st, bk = c.execute("select status, block_kind from tasks where id='t1'").fetchone()
    c.close()
    assert st == "blocked" and bk == "completion"
