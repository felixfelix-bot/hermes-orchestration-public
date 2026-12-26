"""ci_coverage_probe: collect repos from blocked completion cards; classify coverage."""
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import ci_coverage_probe as ccp  # noqa: E402
import gate_engine as ge  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, title text, status text, block_kind text,
                    result text, completed_at integer);
create table task_comments (task_id text, author text, body text, created_at integer);
"""


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    c.execute("insert into tasks values ('t1','x','blocked','completion',?,?)",
              ("ci_evidence repo=o/r head=abc123", int(time.time())))
    c.execute("insert into tasks values ('t2','y','blocked',NULL,?,?)",
              ("ci_evidence repo=o/r head=def456", int(time.time())))
    c.commit()
    c.close()
    return boards


def test_collect_and_probe(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ccp.ge, "BOARDS", boards)
    repos = ccp.collect_repos([])
    assert repos["o/r"]["count"] == 2
    assert set(repos["o/r"]["heads"]) == {"abc123", "def456"}

    seen = []

    def fake(repo):
        seen.append(repo)
        return ("no-coverage", "no kind-9842 results")

    res = ccp.probe([], ngit_tool="/nonexistent", timeout=1, limit_repos=10,
                    probe_fn=fake)
    assert res["repos"] == 1 and res["summary"]["no-coverage"] == 1
    assert seen == ["o/r"]


def test_probe_repo_missing_tool(tmp_path):
    status, detail = ccp.probe_repo("o/r", "/nonexistent/ngit.py", 1)
    assert status == "error" and "not found" in detail
