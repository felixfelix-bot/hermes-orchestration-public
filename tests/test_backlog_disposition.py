"""backlog_disposition: read-only 4-class backlog classifier.

TDD for scripts/kanban/backlog_disposition.py. Fixtures are synthetic board DBs
built in tmp_path so nothing touches the live fleet.
"""
import json
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "kanban"))
import backlog_disposition as bd  # noqa: E402

NOW = 1_800_000_000  # fixed clock for determinism
DAY = 86400

SCHEMA = """
create table tasks (id text primary key, title text, body text, assignee text,
                    status text, priority integer, created_by text,
                    created_at integer, started_at integer, completed_at integer,
                    result text, idempotency_key text, block_kind text,
                    worker_pid integer, urgency text, last_failure_error text);
create table task_runs (id integer primary key autoincrement, task_id text,
                        status text, outcome text, summary text, metadata text,
                        ended_at integer);
create table task_links (parent_id text, child_id text);
create table task_attachments (id integer primary key autoincrement,
                               task_id text, path text);
create table task_comments (task_id text, author text, body text,
                            created_at integer);
"""

TCOLS = ("id,title,body,assignee,status,priority,created_by,created_at,started_at,"
         "completed_at,result,idempotency_key,block_kind,worker_pid,urgency,"
         "last_failure_error")


def _db(boards: Path, board: str) -> sqlite3.Connection:
    d = boards / board
    d.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(d / "kanban.db")
    c.executescript(SCHEMA)
    return c


def _task(c, **kw):
    vals = {
        "id": "t_x", "title": "", "body": "", "assignee": "worker", "status": "todo",
        "priority": 0, "created_by": "user", "created_at": NOW - DAY,
        "started_at": None, "completed_at": None, "result": None,
        "idempotency_key": None, "block_kind": None, "worker_pid": 0,
        "urgency": None, "last_failure_error": None,
    }
    vals.update(kw)
    c.execute(f"insert into tasks ({TCOLS}) values "
              f"({','.join('?' * len(vals))})", tuple(vals.values()))


def _fixture(tmp_path: Path) -> Path:
    boards = tmp_path / "boards"

    # --- board "alpha": class A, B, D ---
    c = _db(boards, "alpha")
    # class A: blocked but a later run completed and result is present
    _task(c, id="t_a_ok", title="land the widget fix", status="blocked",
          created_by="worker", completed_at=NOW - 3600,
          result="merged 3f9a2b1c onto master; PR #412 merged")
    c.execute("insert into task_runs (task_id,status,outcome,summary,metadata,"
              "ended_at) values ('t_a_ok','completed','completed',"
              "'done, sha 3f9a2b1c', '{}', ?)", (NOW - 3600,))
    # negative A: blocked, no result
    _task(c, id="t_a_nores", title="still blocked", status="blocked",
          completed_at=NOW - 3600, result=None)
    # negative A: blocked, completed_at but empty result
    _task(c, id="t_a_empty", title="blocked empty result", status="blocked",
          completed_at=NOW - 3600, result="   ")
    # class B: identical title + same target ref -> duplicate
    _task(c, id="t_b_1", title="reconcile stale fork PR #99",
          status="triage", created_at=NOW - 10 * DAY)
    _task(c, id="t_b_2", title="reconcile stale fork PR #99",
          status="blocked", created_at=NOW - 9 * DAY)
    # class B negative: identical title, DIFFERENT targets, both with a distinct
    # result artifact -> legitimate distinct work, must NOT be grouped
    _task(c, id="t_b_neg1", title="review pr #500 widget", status="todo",
          result="reviewed, approved 1", created_at=NOW - 8 * DAY)
    _task(c, id="t_b_neg2", title="review pr #500 widget", status="todo",
          result="reviewed, changes requested 2", created_at=NOW - 200 * DAY)
    # class D: ready older than 24h
    _task(c, id="t_d_ready_old", title="dispatch me", status="ready",
          created_at=NOW - 5 * DAY)
    # class D negative: ready but fresh (<24h)
    _task(c, id="t_d_ready_new", title="fresh", status="ready",
          created_at=NOW - 3600)
    # triage card (class D)
    _task(c, id="t_d_triage", title="needs a spec", status="triage",
          created_at=NOW - 2 * DAY)
    c.commit()
    c.close()

    # --- board "beta": class C generator spam (template re-minted per TARGET) ---
    c = _db(boards, "beta")
    for i, n in enumerate(range(570, 576)):            # 570..575, one card each
        _task(c, id=f"t_c_{n}", title=f"Review PR #{n}", status="todo",
              created_by="fork-pr-steward", created_at=NOW - (40 - i) * DAY,
              idempotency_key=None)
    # a generator that DOES stamp idempotency keys
    _task(c, id="t_c_idem", title="Watch PR #77", status="ready",
          created_by="pr-watch", created_at=NOW - DAY, idempotency_key="prwatch:77")
    c.commit()
    c.close()

    # --- board "delta": the SAME target re-minted -> B duplicates AND a C
    # pattern with copies_per_target > 1 (the two classes cross-link here) ---
    c = _db(boards, "delta")
    for tid, age in (("t_dup_1", 40), ("t_dup_2", 39), ("t_dup_3", 38)):
        _task(c, id=tid, title="Review PR #900", status="todo",
              created_by="fork-pr-steward", created_at=NOW - age * DAY)
    c.commit()
    c.close()
    return boards


def test_status_taxonomy_and_totals(tmp_path):
    rep = bd.classify(_fixture(tmp_path), now=NOW)
    t = rep["totals"]
    assert t["cards"] == 20
    assert t["active"] == 20          # no terminal cards in the fixture
    assert t["terminal"] == 0
    assert rep["boards"]["alpha"]["statuses"]["blocked"] == 4
    assert rep["boards"]["beta"]["statuses"]["todo"] == 6
    assert rep["boards"]["delta"]["statuses"]["todo"] == 3


def test_class_a_requires_result_and_rederives_run_evidence(tmp_path):
    rep = bd.classify(_fixture(tmp_path), now=NOW)
    a = rep["classes"]["A_stale_status"]
    ids = {c["id"] for c in a["cards"]}
    assert ids == {"t_a_ok"}          # nores + empty excluded
    card = a["cards"][0]
    assert card["recommendation"] == "RECONCILE-STATUS"
    assert card["latest_run_outcome"] == "completed"
    assert card["completed_run_count"] == 1
    # refs re-derived from result/run summary, not trusted status
    assert "#412" in card["refs"] or "3f9a2b1c" in card["refs"]
    assert a["count"] == 1


def test_class_b_requires_a_second_signal(tmp_path):
    rep = bd.classify(_fixture(tmp_path), now=NOW)
    b = rep["classes"]["B_true_duplicates"]
    keys = {g["key"] for g in b["groups"]}
    # same title + shared target/PR id + no distinct artifact + overlapping age
    assert "reconcile stale fork pr #99" in keys
    assert "review pr #900" in keys
    # title-only group with distinct artifacts + different targets is NOT proposed
    assert not any(g["key"] == "review pr #500 widget" for g in b["groups"])
    assert any(r["key"] == "review pr #500 widget"
               for r in b["rejected_single_signal"])
    g = next(g for g in b["groups"] if g["key"] == "reconcile stale fork pr #99")
    assert g["signal"] == "same_target"
    assert g["canonical"] == "t_b_1"           # earliest created_at
    assert g["supersede"] == ["t_b_2"]
    # the delta re-mint: 3 identical cards -> keep earliest, supersede 2
    d = next(g for g in b["groups"] if g["key"] == "review pr #900")
    assert d["canonical"] == "t_dup_1"
    assert d["supersede"] == ["t_dup_2", "t_dup_3"]
    assert b["groups_count"] == 2
    assert b["cards"] == 5


def test_class_b_idempotency_key_group(tmp_path):
    boards = tmp_path / "boards"
    c = _db(boards, "gamma")
    _task(c, id="t_i_1", title="Alpha incident", status="todo",
          idempotency_key="incident:alpha", created_at=NOW - 3 * DAY)
    _task(c, id="t_i_2", title="Totally different wording", status="blocked",
          idempotency_key="incident:alpha", created_at=NOW - 2 * DAY)
    c.commit()
    c.close()
    rep = bd.classify(boards, now=NOW)
    b = rep["classes"]["B_true_duplicates"]
    assert b["groups_count"] == 1
    g = b["groups"][0]
    assert g["signal"] == "same_idempotency_key"
    assert g["canonical"] == "t_i_1"
    assert g["supersede"] == ["t_i_2"]


def test_class_c_generator_pattern_and_stats(tmp_path):
    rep = bd.classify(_fixture(tmp_path), now=NOW)
    c = rep["classes"]["C_generator_spam"]
    pats = {(p["board"], p["pattern"]): p for p in c["patterns"]}
    # beta re-mints the same template across DISTINCT targets: 6 PRs, 1 copy each
    p = pats[("beta", "review pr #N")]
    assert p["count"] == 6
    assert set(p["targets"]) == {"570", "571", "572", "573", "574", "575"}
    assert p["copies_per_target"] == 1.0
    assert p["recommendation"] == "NEEDS-OPERATOR"
    # delta re-mints the SAME target 3x -> copies_per_target > 1, and the
    # pattern cross-links to the class-B duplicate group it explains
    d = pats[("delta", "review pr #N")]
    assert d["count"] == 3
    assert d["copies_per_target"] == 3.0
    assert d["duplicate_groups"] == 1
    # beta spreads across distinct targets -> no duplicate group explained
    assert p["duplicate_groups"] == 0
    gens = {g["created_by"]: g for g in c["generators"]}
    # fork-pr-steward: 9 active cards (6 beta + 3 delta), 0 with an idempotency key
    assert gens["fork-pr-steward"]["active_cards"] == 9
    assert gens["fork-pr-steward"]["with_idempotency_key"] == 0
    assert gens["fork-pr-steward"]["recommendation"] == "NEEDS-OPERATOR"
    # a generator that stamps keys is reported as such
    assert gens["pr-watch"]["with_idempotency_key"] == 1
    assert gens["pr-watch"]["stamps_keys"] is True


def test_class_d_ready_older_than_24h_and_all_triage(tmp_path):
    rep = bd.classify(_fixture(tmp_path), now=NOW)
    d = rep["classes"]["D_genuinely_stale"]
    ready_ids = {c["id"] for c in d["ready_stale"]}
    assert "t_d_ready_old" in ready_ids
    assert "t_d_ready_new" not in ready_ids
    triage_ids = {c["id"] for c in d["triage"]}
    assert {"t_d_triage", "t_b_1"}.issubset(triage_ids)
    assert d["ready_stale_count"] == 1
    assert d["triage_count"] == 2         # alpha only: t_d_triage + t_b_1
    for card in d["ready_stale"]:
        assert card["recommendation"] == "NEEDS-OPERATOR"
        assert card["verdict"] == "?"     # operator fills keep/defer/close


def test_age_buckets_are_deterministic(tmp_path):
    rep = bd.classify(_fixture(tmp_path), now=NOW)
    ab = rep["age_buckets"]["all_active"]
    assert sum(ab.values()) == rep["totals"]["active"]
    assert set(ab) == {"<1h", "1-24h", "1-3d", "3-7d", "7-30d", ">30d"}


def test_read_only_connection_used_everywhere(tmp_path):
    boards = _fixture(tmp_path)
    before = {p: p.stat().st_mtime_ns
              for p in boards.glob("*/kanban.db")}
    bd.classify(boards, now=NOW)
    after = {p: p.stat().st_mtime_ns for p in boards.glob("*/kanban.db")}
    assert before == after                      # nothing written back
    # the helper really opens read-only
    conn = bd.open_ro(boards / "alpha" / "kanban.db")
    try:
        try:
            conn.execute("insert into tasks (id) values ('nope')")
            raised = False
        except sqlite3.OperationalError:
            raised = True
        assert raised, "open_ro must refuse writes"
    finally:
        conn.close()


def test_deterministic_output(tmp_path):
    boards = _fixture(tmp_path)
    a = bd.classify(boards, now=NOW)
    b = bd.classify(boards, now=NOW)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def test_markdown_has_classes_and_verdicts(tmp_path):
    rep = bd.classify(_fixture(tmp_path), now=NOW)
    md = bd.render_markdown(rep)
    for token in ("A. Stale status", "B. True duplicates", "C. Generator spam",
                  "D. Genuinely stale work", "RECONCILE-STATUS", "SUPERSEDE",
                  "NEEDS-OPERATOR", "read-only"):
        assert token in md
    assert "t_a_ok" in md and "t_b_2" in md


def test_missing_columns_and_empty_boards_tolerated(tmp_path):
    boards = tmp_path / "boards"
    d = boards / "minimal"
    d.mkdir(parents=True)
    c = sqlite3.connect(d / "kanban.db")
    c.execute("create table tasks (id text, status text, title text)")
    c.execute("insert into tasks values ('t1','todo','bare')")
    c.commit()
    c.close()
    (boards / "empty").mkdir()
    sqlite3.connect(boards / "empty" / "kanban.db").close()
    rep = bd.classify(boards, now=NOW)
    assert rep["totals"]["cards"] == 1
    assert rep["classes"]["A_stale_status"]["count"] == 0


def test_default_boards_dir_is_the_live_kanban_dir():
    p = bd.default_boards_dir()
    assert p.name == "boards"
    assert p.parent.name == "kanban"
    assert p.is_absolute()


def test_bucket_boundaries_and_none():
    assert bd.bucket_of(None) == ">30d"
    assert bd.bucket_of(0.01) == "<1h"
    assert bd.bucket_of(0.5) == "1-24h"
    assert bd.bucket_of(2) == "1-3d"
    assert bd.bucket_of(5) == "3-7d"
    assert bd.bucket_of(20) == "7-30d"
    assert bd.bucket_of(400) == ">30d"


def test_epoch_and_refs_helpers():
    assert bd._to_epoch(None) is None
    assert bd._to_epoch("not-a-date") is None
    assert bd._to_epoch("2020-01-01T00:00:00Z") == 1577836800.0
    r = bd._refs("merged abc1234def via https://github.com/x/y/pull/412 ; PR #99")
    assert "#412" in r and "#99" in r
    assert any(u.startswith("https://github.com") for u in r)
    assert "abc1234def" in r


def test_board_filter_limits_scan(tmp_path):
    rep = bd.classify(_fixture(tmp_path), now=NOW, board_filter=["beta"])
    assert set(rep["boards"]) == {"beta"}
    assert rep["totals"]["cards"] == 7


def test_main_writes_json_and_markdown(tmp_path, capsys):
    boards = _fixture(tmp_path)
    jout = tmp_path / "inv.json"
    mout = tmp_path / "dispo.md"
    rc = bd.main(["--boards-dir", str(boards), "--json-out", str(jout),
                  "--md-out", str(mout), "--now", str(NOW)])
    assert rc == 0
    data = json.loads(jout.read_text())
    assert data["totals"]["cards"] == 20
    assert data["mode"] == "read-only"
    md = mout.read_text()
    assert "A. Stale status" in md and "RECONCILE-STATUS" in md
    assert "backlog-disposition" in capsys.readouterr().out


def test_main_json_stdout_no_write(tmp_path, capsys):
    boards = _fixture(tmp_path)
    rc = bd.main(["--boards-dir", str(boards), "--json", "--no-write",
                  "--now", str(NOW), "--md-limit", "1"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "read-only"
    assert data["classes"]["D_genuinely_stale"]["ready_stale_count"] == 1


def test_main_json_stdout_is_pure_json_when_writing(tmp_path, capsys):
    """--json must keep stdout machine-parseable even when it also writes files.

    Regression: the "wrote <path>" progress lines went to stdout as well, so
    `backlog_disposition.py --json | jq` died with 'Extra data: line 19003'.
    Progress lines belong on stderr; only the JSON goes to stdout.
    """
    boards = _fixture(tmp_path)
    jout = tmp_path / "inv.json"
    mout = tmp_path / "dispo.md"
    rc = bd.main(["--boards-dir", str(boards), "--json", "--json-out", str(jout),
                  "--md-out", str(mout), "--now", str(NOW)])
    assert rc == 0
    out = capsys.readouterr()
    data = json.loads(out.out)               # must be pure JSON, no trailing text
    assert data["mode"] == "read-only"
    assert data["totals"]["cards"] == 20
    assert "wrote" in out.err                # progress still reported, on stderr
    assert "wrote" not in out.out
    assert jout.exists() and mout.exists()


def test_class_a_splits_evidence_backed_from_self_report_only(tmp_path):
    """A blocked card's own `result` column is a self-report, not evidence.

    Only a completed task_runs.outcome makes the reconciliation mechanical; a
    card with no completed run must not be proposed for bulk RECONCILE-STATUS.
    """
    boards = tmp_path / "boards"
    c = _db(boards, "alpha")
    _task(c, id="t_a_ev", title="landed the thing", status="blocked",
          completed_at=NOW - 3600, result="merged deadbeef onto master")
    c.execute("insert into task_runs (task_id,status,outcome,summary,metadata,"
              "ended_at) values ('t_a_ev','completed','completed','ok','{}',?)",
              (NOW - 3600,))
    _task(c, id="t_a_sr", title="claimed done", status="blocked",
          completed_at=NOW - 3600, result="done, trust me")
    c.execute("insert into task_runs (task_id,status,outcome,summary,metadata,"
              "ended_at) values ('t_a_sr','blocked','blocked','nope','{}',?)",
              (NOW - 3600,))
    c.commit()
    c.close()
    rep = bd.classify(boards, now=NOW)
    a = rep["classes"]["A_stale_status"]
    assert a["count"] == 2
    assert a["evidence_backed_count"] == 1
    assert a["verify_first_count"] == 1
    by = {card["id"]: card for card in a["cards"]}
    assert by["t_a_ev"]["recommendation"] == "RECONCILE-STATUS"
    assert by["t_a_ev"]["self_report_only"] is False
    assert by["t_a_sr"]["self_report_only"] is True
    assert by["t_a_sr"]["recommendation"] != "RECONCILE-STATUS"
    md = bd.render_markdown(rep)
    assert "t_a_sr" in md and "t_a_ev" in md
    assert "verify" in md.lower()


def test_render_markdown_truncates_with_pointer(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    rep = bd.classify(empty, now=NOW)
    # empty classification still renders the four class headers
    md = bd.render_markdown(rep, limit=1)
    assert "## A. Stale status" in md and "## D. Genuinely stale work" in md
    assert "NEEDS-OPERATOR" in md
