"""ci_exempt_repos: a repo with no ngit CI coverage skips ONLY ci_evidence."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import gate_engine as ge  # noqa: E402

SPEC = {
    "version": 1, "default_tier": "code",
    "tiers": {"code": {"enforce": "block", "require": ["tests_green", "ci_evidence"]},
              "docs": {"enforce": "advisory", "require": []}},
    "tag_tiers": {"docs": "docs"},
    "board_tiers": {},
    "ci_exempt_repos": ["market", "cashubtc/coco"],
}

SCHEMA = """
create table tasks (id text primary key, title text, body text, assignee text,
                    result text, status text, completed_at integer, created_at integer);
create table task_comments (task_id text, author text, body text, created_at integer);
"""


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    c.execute("insert into tasks (id,title,body,assignee,result,status,created_at) "
              "values ('t1','x','','worker-base','ci_evidence repo=market head=abc1234',"
              "'done',1)")
    c.commit()
    c.close()
    return boards


def _norm(s):
    return {str(x).strip().lower() for x in s}


def test_ci_exempt_repos_normalization():
    assert _norm(ge.ci_exempt_repos(SPEC)) == {"market", "cashubtc/coco"}


def test_match_full_and_basename():
    assert ge._ci_repo_exempt({"repo": "market"}, SPEC) is True
    assert ge._ci_repo_exempt({"repo": "PlebeianApp/market"}, SPEC) is True
    assert ge._ci_repo_exempt({"repo": "cashubtc/coco"}, SPEC) is True
    assert ge._ci_repo_exempt({"repo": "tollgate-module-basic-go"}, SPEC) is False
    assert ge._ci_repo_exempt(None, SPEC) is False


def test_evaluate_task_skips_only_ci_evidence(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    res = ge.evaluate_task("b", "t1", gates=SPEC)
    assert res["ci_exempt"] is True
    assert "ci_evidence" not in (res.get("missing") or [])
    # Other code-tier gates still apply.
    assert "tests_green" in (res.get("missing") or [])


def test_non_exempt_repo_still_requires_ci(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.execute("update tasks set result='ci_evidence repo=OpenTollGate/tollgate-module-basic-go "
              "head=abc1234' where id='t1'")
    c.commit(); c.close()
    # run_ci_evidence would shell out; force unavailable so nothing hangs, and
    # assert the gate is still demanded for a covered repo.
    monkeypatch.setattr(ge, "run_ci_evidence",
                        lambda *a, **k: {"verdict": "no_results", "exit": 2})
    res = ge.evaluate_task("b", "t1", gates=SPEC)
    assert res["ci_exempt"] is False
    assert "ci_evidence" in (res.get("missing") or [])
