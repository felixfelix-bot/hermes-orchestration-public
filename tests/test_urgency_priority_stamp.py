"""urgency_priority_stamp: raise priority on urgency=now, never lower it."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import urgency_priority_stamp as ups  # noqa: E402
import gate_engine as ge  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, status text, urgency text, priority integer);
"""


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    db = boards / "b" / "kanban.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    for r in [("t_now", "ready", "now", 0),
              ("t_now_hi", "ready", "now", 9),
              ("t_soon", "ready", "soon", 0),
              ("t_sched", "scheduled", "now", 1)]:
        c.execute("insert into tasks values (?,?,?,?)", r)
    c.commit()
    c.close()
    return boards


def test_stamp(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(ups.ge, "BOARDS", boards)
    res = ups.stamp([], priority=8)
    assert {c["id"] for c in res["changed"]} == {"t_now", "t_sched"}
    c = sqlite3.connect(boards / "b" / "kanban.db")
    prios = dict(c.execute("select id,priority from tasks").fetchall())
    c.close()
    assert prios["t_now"] == 8
    assert prios["t_sched"] == 8
    assert prios["t_now_hi"] == 9     # never lowered
    assert prios["t_soon"] == 0       # only urgency=now


def test_dry_run_no_write(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ups.ge, "BOARDS", boards)
    res = ups.stamp([], priority=8, dry_run=True)
    assert len(res["changed"]) == 2
    c = sqlite3.connect(boards / "b" / "kanban.db")
    prios = dict(c.execute("select id,priority from tasks").fetchall())
    c.close()
    assert prios["t_now"] == 0
