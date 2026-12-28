"""decompose_eligibility: free deterministic pre-gate for auto-decompose."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import decompose_eligibility as de  # noqa: E402

MULTI_TITLE = "Implement per-lane health states, backoff, and admission gating"
MULTI_BODY = (
    "- map the current lane health states\n"
    "- add per-lane cooldown\n"
    "- wire admission read sites\n"
)


def test_should_decompose_multi_deliverable():
    ok, why = de.should_decompose(title=MULTI_TITLE, body=MULTI_BODY)
    assert ok and why == "eligible"


def test_should_decompose_single_deliverable_is_skipped():
    ok, why = de.should_decompose(
        title="Bump the local model pin to a newer build", body="")
    assert not ok and "single deliverable" in why


def test_should_decompose_no_decompose_marker():
    ok, why = de.should_decompose(
        title=MULTI_TITLE, body=MULTI_BODY + "\nno-decompose this one")
    assert not ok and why == "no-decompose marker"


def test_should_decompose_already_specified_or_has_children():
    assert de.should_decompose(title=MULTI_TITLE, body=MULTI_BODY,
                               specified=True)[0] is False
    assert de.should_decompose(title=MULTI_TITLE, body=MULTI_BODY,
                               has_children=True)[0] is False


def test_should_decompose_status_and_title_guards():
    assert de.should_decompose(title=MULTI_TITLE, body=MULTI_BODY,
                               status="ready")[0] is False
    assert de.should_decompose(title="t", body="x")[0] is False


def test_should_decompose_failure_trigger():
    ok, why = de.should_decompose(
        title=MULTI_TITLE, body=MULTI_BODY, fail_trigger=2,
        consecutive_failures=1)
    assert not ok and "failure-trigger not reached" in why
    ok, _ = de.should_decompose(
        title=MULTI_TITLE, body=MULTI_BODY, fail_trigger=2,
        consecutive_failures=2)
    assert ok


SCHEMA = """
create table tasks (id text primary key, title text, body text, status text,
                    consecutive_failures integer default 0);
create table task_events (id integer primary key autoincrement, task_id text,
                          kind text, payload text, created_at integer);
create table task_links (parent_id text not null, child_id text not null,
                         primary key (parent_id, child_id));
"""


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    rows = [
        ("t_multi", MULTI_TITLE, MULTI_BODY, "triage", 0),
        ("t_single", "Bump the local model pin to a newer build", "", "triage", 0),
        ("t_marker", MULTI_TITLE, MULTI_BODY + "\nno-decompose", "triage", 0),
        ("t_spec", MULTI_TITLE, MULTI_BODY, "triage", 0),
        ("t_child", MULTI_TITLE, MULTI_BODY, "triage", 0),
        ("t_fail", MULTI_TITLE, MULTI_BODY, "triage", 3),
        ("t_done", MULTI_TITLE, MULTI_BODY, "done", 0),
    ]
    for r in rows:
        c.execute("insert into tasks (id,title,body,status,consecutive_failures)"
                  " values (?,?,?,?,?)", r)
    c.execute("insert into task_events (task_id,kind,payload,created_at) "
              "values ('t_spec','specified','{}',1)")
    c.execute("insert into task_links (parent_id,child_id) values "
              "('t_child','t_grandchild')")
    c.commit()
    c.close()
    return boards


def test_triage_eligibility_scan(tmp_path):
    boards = _mk(tmp_path)
    eligible, reasons, skipped = de.triage_eligibility(boards)
    assert sorted(eligible) == ["t_fail", "t_multi"]
    assert "t_spec" in skipped and "t_child" in skipped
    assert "t_done" not in eligible and "t_done" not in skipped  # not triage
    assert reasons["already specified/decomposed"] == 2
    assert reasons["no-decompose marker"] == 1
    assert reasons["single deliverable (no fan-out shape)"] == 1


def test_triage_eligibility_failure_trigger(tmp_path):
    boards = _mk(tmp_path)
    # fail_trigger=2: only t_fail (3 failures) clears the trigger.
    eligible, _, _ = de.triage_eligibility(boards, fail_trigger=2)
    assert eligible == ["t_fail"]
    # fail_trigger=4: nothing clears 4.
    eligible, _, _ = de.triage_eligibility(boards, fail_trigger=4)
    assert eligible == []


def test_triage_eligibility_empty_dir(tmp_path):
    (tmp_path / "boards").mkdir()
    eligible, reasons, skipped = de.triage_eligibility(tmp_path / "boards")
    assert eligible == [] and skipped == [] and reasons == {}


def test_opt_in_and_recon_helpers():
    multi = "- a\n- b\n- c\n"
    long_title = "implement the feature across both systems"
    ok, why = de.should_decompose(title=long_title, body=multi,
                                  opt_in_only=True,
                                  opt_in_created_by=("manager",))
    assert not ok and "not opted in" in why
    assert de.should_decompose(title="#decompose " + long_title, body=multi,
                               opt_in_only=True)[0]
    assert de.should_decompose(title=long_title, body=multi,
                               created_by="manager", opt_in_only=True,
                               opt_in_created_by=("manager",))[0]
    assert de.has_opt_in_marker("x #decompose y")
    assert de.is_recon("Read-only audit of lane opencode_go")
    assert not de.is_recon("Implement per-lane backoff")


def test_triage_eligibility_opt_in_required(tmp_path):
    boards = _mk(tmp_path)
    eligible, reasons, _ = de.triage_eligibility(boards, opt_in_only=True)
    assert eligible == []  # fixture cards carry no #decompose marker
    assert reasons.get("not opted in (#decompose or allowlisted creator)", 0) >= 1
