"""operator_gated_audit: classify gated blocks; release only stale dependencies."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import operator_gated_audit as oga  # noqa: E402
import gate_engine as ge  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, title text, status text, block_kind text,
                    completed_at integer, worker_pid integer);
create table task_comments (task_id text, author text, body text, created_at integer);
create table task_events (id integer primary key autoincrement, task_id text,
                          run_id integer, kind text, payload text, created_at integer);
"""


def test_klass():
    assert oga._klass("fleet-offload:node-b", []) == "fleet_offload_handshake"
    assert oga._klass("needs_input: pick a lane", []) == "operator_hold"
    assert oga._klass("capability: needs gpu", []) == "operator_hold"
    assert oga._klass("", [], block_kind="capability") == "operator_hold"
    assert oga._klass("", [], block_kind="needs_input") == "operator_hold"
    assert oga._klass("", ["done"]) == "stale_dependency"
    assert oga._klass("", ["archived", "done"]) == "stale_dependency"
    assert oga._klass("", ["running"]) == "open_dependency"
    assert oga._klass("", []) == "unknown"
    assert oga._klass("parents_not_done", []) == "dependency_no_edge"


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    c.execute("insert into tasks values ('t_p1','p','done',NULL,1,NULL)")
    c.execute("insert into tasks values ('t_p2','p','running',NULL,NULL,NULL)")
    c.execute("insert into tasks values ('t_stale','x','blocked',NULL,NULL,NULL)")
    c.execute("insert into tasks values ('t_open','y','blocked',NULL,NULL,NULL)")
    c.execute("insert into task_events (task_id,kind,payload) "
              "values ('t_stale','linked','{\"parent\":\"t_p1\"}')")
    c.execute("insert into task_events (task_id,kind,payload) "
              "values ('t_open','linked','{\"parent\":\"t_p2\"}')")
    c.commit()
    c.close()
    return boards


def test_audit_and_release(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(oga.ge, "BOARDS", boards)
    res = oga.audit([])
    by = {r["id"]: r["klass"] for r in res["rows"]}
    assert by["t_stale"] == "stale_dependency"
    assert by["t_open"] == "open_dependency"
    assert res["summary"]["stale_dependency"] == 1

    calls = []
    rel = oga.release_stale(res, apply=True,
                            unblock_fn=lambda b, t: (calls.append((b, t)) or (True, "ok")))
    assert calls == [("b", "t_stale")]
    assert [r["id"] for r in rel if r.get("applied")] == ["t_stale"]
