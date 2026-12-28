"""decomposer_backlog_sweep: archive stale auto-decomposer leftovers, guarded."""
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import decomposer_backlog_sweep as sweep  # noqa: E402

NOW = int(time.time())
SCHEMA = """
create table tasks (id text primary key, title text, status text,
                    created_by text, created_at integer, completed_at integer,
                    worker_pid integer);
create table task_links (parent_id text, child_id text);
create table task_comments (task_id text, author text, body text,
                            created_at integer);
"""


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    rows = [
        ("t_old", "stale leftover", "todo", "auto-decomposer",
         NOW - 10 * 86400, None, 0),
        ("t_new", "recent leftover", "todo", "auto-decomposer",
         NOW - 1 * 86400, None, 0),
        ("t_worker", "has a worker", "todo", "auto-decomposer",
         NOW - 10 * 86400, None, 4242),
        ("t_parent", "has open child", "triage", "auto-decomposer",
         NOW - 10 * 86400, None, 0),
        ("t_user", "human card", "todo", "user", NOW - 10 * 86400, None, 0),
        ("t_child", "child", "ready", "auto-decomposer",
         NOW - 5 * 86400, None, 0),
    ]
    for r in rows:
        c.execute("insert into tasks values (?,?,?,?,?,?,?)", r)
    c.execute("insert into task_links values ('t_parent','t_child')")
    c.commit()
    c.close()
    return boards


def test_scan_only_unguarded_stale_auto_decomposer(tmp_path):
    cands = sweep.scan(_mk(tmp_path), age_days=7, now=NOW)
    assert [c["id"] for c in cands] == ["t_old"]


def test_apply_archives_candidates(tmp_path):
    boards = _mk(tmp_path)
    cands = sweep.scan(boards, age_days=7, now=NOW)
    done = sweep.apply(cands, boards, now=NOW)
    assert [d["id"] for d in done] == ["t_old"]
    c = sqlite3.connect(boards / "b" / "kanban.db")
    st = dict(c.execute("select id,status from tasks").fetchall())
    comment = c.execute("select body from task_comments where task_id='t_old'"
                        ).fetchone()
    c.close()
    assert st["t_old"] == "archived"
    assert st["t_new"] == "todo" and st["t_worker"] == "todo"
    assert st["t_parent"] == "triage" and st["t_user"] == "todo"
    assert comment and "decomposer-backlog-sweep" in comment[0]


def test_iso_created_at_supported(tmp_path):
    boards = tmp_path / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    old = "2020-01-01T00:00:00Z"
    c.execute("insert into tasks values ('t_iso','x','todo','auto-decomposer',"
              "?,NULL,0)", (old,))
    c.commit()
    c.close()
    cands = sweep.scan(boards, age_days=7, now=NOW)
    assert [x["id"] for x in cands] == ["t_iso"]
