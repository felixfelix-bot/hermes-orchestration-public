"""ready_task_classify: DEAD / REVIEW / ACTIVE over the ready set."""
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import ready_task_classify as rtc  # noqa: E402
import gate_engine as ge  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, title text, status text, result text,
                    body text, created_at integer, completed_at integer,
                    worker_pid integer, urgency text, consecutive_failures integer);
create table task_comments (task_id text, author text, body text, created_at integer);
create table task_events (id integer primary key autoincrement, task_id text,
                          run_id integer, kind text, payload text, created_at integer);
"""

NOW = int(time.time())


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    db = boards / "b" / "kanban.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    rows = [
        ("t_dead", "merged", "ready",
         "https://github.com/o/r/pull/5 merged", "", NOW - 86400, None, None, "now", 0),
        ("t_dup1", "dup one", "ready", "idempotency_key: abc", "",
         NOW - 10 * 86400, None, None, "soon", 0),
        ("t_dup2", "dup two", "ready", "idempotency_key: abc", "",
         NOW - 3 * 86400, None, None, "soon", 0),
        ("t_par", "terminal parent", "ready", "work", "",
         NOW - 2 * 86400, None, None, "soon", 0),
        ("t_fail", "failure limit", "ready", "work", "",
         NOW - 2 * 86400, None, None, "soon", 5),
        ("t_stale", "stale", "ready", "work", "",
         NOW - 40 * 86400, None, None, "soon", 0),
        ("t_active", "fresh", "ready", "work", "", NOW - 3600, None, None, "now", 0),
        ("t_p", "parent card", "done", "done work", "", NOW - 10 * 86400, NOW, None, "soon", 0),
    ]
    for r in rows:
        c.execute("insert into tasks (id,title,status,result,body,created_at,"
                  "completed_at,worker_pid,urgency,consecutive_failures) "
                  "values (?,?,?,?,?,?,?,?,?,?)", r)
    c.execute("insert into task_events (task_id,kind,payload,created_at) "
              "values ('t_par','linked','{\"parent\":\"t_p\"}',?)", (NOW - 7200,))
    c.commit()
    c.close()
    return boards


def test_classes(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(rtc.ge, "BOARDS", boards)
    res = rtc.classify([], now=NOW)
    by_id = {r["id"]: r["klass"] for r in res["rows"]}
    assert by_id["t_dead"] == "DEAD"
    assert by_id["t_dup1"] == "ACTIVE"   # earliest copy survives
    assert by_id["t_dup2"] == "DEAD"     # duplicate idempotency key
    assert by_id["t_par"] == "REVIEW"    # terminal parent
    assert by_id["t_fail"] == "REVIEW"   # failure-limit
    assert by_id["t_stale"] == "REVIEW"  # >30d, no PR/parent
    assert by_id["t_active"] == "ACTIVE"
    assert res["summary"] == {"DEAD": 2, "REVIEW": 3, "ACTIVE": 2}


def test_apply_dead_archives_only_dead(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(rtc.ge, "BOARDS", boards)
    res = rtc.classify([], now=NOW)
    arch = rtc.apply_dead(res, now=NOW)
    assert {a["id"] for a in arch} == {"t_dead", "t_dup2"}
    c = sqlite3.connect(boards / "b" / "kanban.db")
    st = dict(c.execute("select id,status from tasks").fetchall())
    c.close()
    assert st["t_dead"] == "archived" and st["t_dup2"] == "archived"
    assert st["t_active"] == "ready" and st["t_par"] == "ready"


def test_census_signature_edges():
    def result(total, active=None, **classes):
        summary = {"DEAD": 0, "REVIEW": 0, "ACTIVE": total if active is None else active}
        summary.update(classes)
        return {"total_ready": total, "summary": summary}
    msg, sig = rtc.census_message(result(5))
    assert msg and sig["total"] == 5 and sig["alerted_at"]
    assert rtc.census_message(result(5), sig)[0] is None
    assert rtc.census_message(result(8), sig)[0] is None
    msg10, sig10 = rtc.census_message(result(15), sig)
    assert "total=15 (+10)" in msg10 and "ACTIVE=15 (+10)" in msg10
    assert rtc.census_message(result(16), sig10)[0] is None
    assert rtc.census_message(result(184, active=5, DEAD=179), sig)[0]
    assert rtc.census_message(result(5), sig10)[0]
    assert rtc.census_message(result(12), sig)[0] is None
    assert rtc.census_message(result(13), sig)[0] is None
    assert "total=15 (+10)" in rtc.census_message(result(15), sig)[0]
    assert rtc.census_message(result(5), sig, explicit=True)[0] is None
    assert "state/reports" in str(rtc.SIGNATURE_FILE)


def test_census_deltas_use_last_alerted_baseline():
    r = lambda n: {"total_ready": n, "summary": {"DEAD": 0, "REVIEW": 0, "ACTIVE": n}}
    _, baseline = rtc.census_message(r(1000))
    for total in (1005, 1008, 1009):
        assert rtc.census_message(r(total), baseline)[0] is None
    message, _ = rtc.census_message(r(1013), baseline)
    assert "total=1013 (+13)" in message


def test_census_min_delta_is_env_overridable(monkeypatch):
    monkeypatch.setattr(rtc, "MIN_DELTA", 3)
    r = lambda n: {"total_ready": n, "summary": {"DEAD": 0, "REVIEW": 0, "ACTIVE": n}}
    _, baseline = rtc.census_message(r(10))
    assert rtc.census_message(r(13), baseline)[0]


def test_persisted_material_baseline(tmp_path, monkeypatch, capsys):
    import json
    sig = tmp_path / "signature.json"
    art = tmp_path / "artifact.json"
    dig = tmp_path / "artifact.md"
    monkeypatch.setattr(rtc, "SIGNATURE_FILE", sig)
    monkeypatch.setattr(rtc.ge, "load_gates", lambda: {})
    result = {"total_ready": 1000, "summary": {"ACTIVE": 1000},
              "generated_at": "test", "rows": []}
    monkeypatch.setattr(rtc, "classify", lambda *a, **kw: result)
    args = ["--artifact", str(art)]
    assert rtc.main(args) == 0
    assert "total=1000" in capsys.readouterr().out
    baseline = sig.read_bytes()
    assert json.loads(baseline)["alerted_at"]
    for n in (1000, 1003, 1005, 1008, 1009):
        result["total_ready"] = result["summary"]["ACTIVE"] = n
        assert rtc.main(args) == 0
        assert capsys.readouterr().out == ""
        assert sig.read_bytes() == baseline
        assert json.loads(art.read_text())["total_ready"] == n
        assert dig.exists()
    assert rtc.main(args + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert sig.read_bytes() == baseline
    result["total_ready"] = result["summary"]["ACTIVE"] = 1013
    assert rtc.main(args) == 0
    assert "total=1013 (+13)" in capsys.readouterr().out
    assert json.loads(sig.read_text())["total"] == 1013


def test_class_transitions_and_class_only_delta(monkeypatch):
    monkeypatch.setattr(rtc, "MIN_DELTA", 200)
    old = {"total": 1000, "ACTIVE": 1000}
    r = {"total_ready": 1000, "summary": {"ACTIVE": 821, "DEAD": 179}}
    message, baseline = rtc.census_message(r, old)
    assert "DEAD=179 (+179)" in message
    r["summary"] = {"ACTIVE": 1000}
    message, _ = rtc.census_message(r, baseline)
    assert "DEAD=0 (-179)" in message
    monkeypatch.setattr(rtc, "MIN_DELTA", 10)
    old = {"total": 1000, "ACTIVE": 500, "DEAD": 500}
    r["summary"] = {"ACTIVE": 510, "DEAD": 490}
    assert rtc.census_message(r, old)[0]


def test_environment_threshold(monkeypatch):
    import runpy
    monkeypatch.setenv("CENSUS_MIN_DELTA", "13")
    loaded = runpy.run_path(rtc.__file__)
    assert loaded["MIN_DELTA"] == 13
    r = lambda n: {"total_ready": n, "summary": {"ACTIVE": n}}
    _, baseline = loaded["census_message"](r(1000))
    for n in (1005, 1008, 1012):
        assert loaded["census_message"](r(n), baseline)[0] is None
    assert "total=1013 (+13)" in loaded["census_message"](r(1013), baseline)[0]
SCHEMA_TITLE = SCHEMA + (
    "create table task_links (parent_id text not null, child_id text not null,"
    " primary key (parent_id, child_id));"
)
DUP_TITLE = "Reconcile stale fork PR plebeian/market#1331 (target master)"
DUP_TITLE2 = "Investigate ollama_cloud_4 quota headroom (probe returns 429)"
DUP_TITLE3 = "Duplicate card held by a live worker"


def _mk_title(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    db = boards / "b" / "kanban.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA_TITLE)
    rows = [
        ("t_d1", DUP_TITLE, "ready", "work", "", NOW - 10 * 86400, None, None, "soon", 0),
        ("t_d2", DUP_TITLE, "ready", "work", "", NOW - 2 * 86400, None, None, "soon", 0),
        ("t_hi1", DUP_TITLE2, "ready", "work", "", NOW - 10 * 86400, None, None, "soon", 0),
        ("t_hi2", DUP_TITLE2, "ready", "work", "", NOW - 2 * 86400, None, None, "soon", 0),
        ("t_w1", DUP_TITLE3, "ready", "work", "", NOW - 10 * 86400, None, None, "soon", 0),
        ("t_w2", DUP_TITLE3, "ready", "work", "", NOW - 2 * 86400, None, 4242, "soon", 0),
        ("t_child", "child of hi2", "ready", "work", "", NOW - 86400, None, None, "soon", 0),
    ]
    for r in rows:
        c.execute("insert into tasks (id,title,status,result,body,created_at,"
                  "completed_at,worker_pid,urgency,consecutive_failures) "
                  "values (?,?,?,?,?,?,?,?,?,?)", r)
    c.execute("insert into task_links (parent_id, child_id) "
              "values ('t_hi2','t_child')")
    c.commit()
    c.close()
    return boards


def test_title_duplicates_flagged_dead_with_dup_of(tmp_path, monkeypatch):
    boards = _mk_title(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(rtc.ge, "BOARDS", boards)
    res = rtc.classify([], now=NOW)
    by_id = {r["id"]: r for r in res["rows"]}
    assert by_id["t_d1"]["klass"] == "ACTIVE"      # earliest survives
    assert by_id["t_d2"]["klass"] == "DEAD"
    assert by_id["t_d2"]["dup_of"] == "t_d1"
    assert by_id["t_hi2"]["klass"] == "DEAD"
    assert by_id["t_hi2"]["dup_of"] == "t_hi1"
    assert by_id["t_w2"]["klass"] == "DEAD"
    assert by_id["t_w2"]["dup_of"] == "t_w1"
    assert by_id["t_child"]["klass"] == "ACTIVE"    # unique title


def test_apply_supersede_guards_worker_and_children(tmp_path, monkeypatch):
    boards = _mk_title(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(rtc.ge, "BOARDS", boards)
    res = rtc.classify([], now=NOW)
    sup = rtc.apply_supersede(res, now=NOW)
    assert {s["id"] for s in sup} == {"t_d2"}       # hi2 has open child; w2 has pid
    assert sup[0]["supersedes"] == "t_d1"
    c = sqlite3.connect(boards / "b" / "kanban.db")
    st = dict(c.execute("select id,status from tasks").fetchall())
    comment = c.execute("select body from task_comments where task_id='t_d2'"
                        ).fetchone()
    ev = c.execute("select payload from task_events where task_id='t_d2' "
                   "and kind='linked'").fetchone()
    c.close()
    assert st["t_d2"] == "archived" and st["t_d1"] == "ready"
    assert st["t_hi2"] == "ready" and st["t_w2"] == "ready"
    assert comment and "SUPERSEDE" in comment[0] and "t_d1" in comment[0]
    assert ev and "supersedes" in ev[0]


def test_statuses_option_scans_beyond_ready(tmp_path, monkeypatch):
    boards = tmp_path / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA_TITLE)
    dup = "Investigate ollama_cloud_4 quota headroom (probe returns 429)"
    rows = [
        ("t_todo1", dup, "todo", "work", "", NOW - 10 * 86400, None, None, "soon", 0),
        ("t_todo2", dup, "todo", "work", "", NOW - 2 * 86400, None, None, "soon", 0),
    ]
    for r in rows:
        c.execute("insert into tasks (id,title,status,result,body,created_at,"
                  "completed_at,worker_pid,urgency,consecutive_failures) "
                  "values (?,?,?,?,?,?,?,?,?,?)", r)
    c.commit()
    c.close()
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(rtc.ge, "BOARDS", boards)
    # default scan (ready) does not see the todo duplicates
    assert rtc.classify([], now=NOW)["rows"] == []
    # widened scan does, and supersede collapses the later copy
    res = rtc.classify([], now=NOW, statuses=("todo",))
    by_id = {r["id"]: r for r in res["rows"]}
    assert by_id["t_todo2"]["klass"] == "DEAD"
    assert by_id["t_todo2"]["dup_of"] == "t_todo1"
    assert {s["id"] for s in rtc.apply_supersede(res, now=NOW)} == {"t_todo2"}


def test_iso_created_at_is_parsed(tmp_path, monkeypatch):
    """Some boards store created_at as an ISO-8601 string, not an epoch int."""
    boards = tmp_path / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    c.execute("insert into tasks (id,title,status,result,body,created_at,"
              "completed_at,worker_pid,urgency,consecutive_failures) values "
              "('t_iso','fresh iso','ready','work','',?,NULL,NULL,'now',0)",
              ("2026-10-09T19:10:00Z",))
    c.commit()
    c.close()
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(rtc.ge, "BOARDS", boards)
    rows = rtc.classify([], now=NOW)["rows"]
    assert rows and rows[0]["id"] == "t_iso"
    assert rows[0]["age_days"] is not None
