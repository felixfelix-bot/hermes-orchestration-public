"""gate_tick: a done-but-ungated card is tagged completion (not operator-blocked)
and is never re-commented (2026-09-20)."""
import importlib.util
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import gate_tick  # noqa: E402
import gate_engine as ge  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, title text, body text, assignee text,
                    result text, status text, block_kind text,
                    completed_at integer, created_at integer);
create table task_comments (task_id text, author text, body text, created_at integer);
"""


def _setup(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    db = boards / "b" / "kanban.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    c.execute("insert into tasks (id,title,status,completed_at) values ('t1','x','done',?)",
              (int(time.time()),))
    c.commit()
    c.close()
    return boards, db


def test_completion_tagged_and_idempotent(tmp_path, monkeypatch):
    boards, db = _setup(tmp_path)
    monkeypatch.setattr(gate_tick, "BOARDS", boards)
    monkeypatch.setattr(gate_tick, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ge, "evidence_text", lambda conn, tid, res: "")
    monkeypatch.setattr(ge, "parse_ci_evidence", lambda text: {})
    monkeypatch.setattr(ge, "evaluate_task", lambda board, tid, gates: {
        "verdict": "block", "missing": ["ci_evidence", "cold_cross_family_review"],
        "tier": "code", "author_family": "deepseek"})

    gate_tick.tick([], 1440, gates={}, report=False)
    c = sqlite3.connect(db)
    status, bk = c.execute("select status, block_kind from tasks where id='t1'").fetchone()
    n1 = c.execute("select count(*) from task_comments where task_id='t1'").fetchone()[0]
    assert status == "blocked"
    assert bk == "completion"          # distinct from an operator block
    assert n1 == 1

    # second tick: same verdict/head -> no new comment, still tagged completion
    gate_tick.tick([], 1440, gates={}, report=False)
    n2 = c.execute("select count(*) from task_comments where task_id='t1'").fetchone()[0]
    body = c.execute("select body from task_comments where task_id='t1'").fetchone()[0]
    c.close()
    assert n2 == 1                      # idempotent — no re-comment
    assert "BLOCKED" in body and "completion-pending" in body
