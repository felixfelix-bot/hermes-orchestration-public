"""Tests for applying finished batch jobs to cards."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import batch_queue as bq  # noqa: E402
import batch_result_consumer as bc  # noqa: E402


def _job(job_id, content=None, error=None):
    result = {"custom_id": "c-0"}
    if error:
        result["error"] = {"message": error}
    else:
        result["response"] = {"status_code": 200,
                              "body": {"choices": [{"message": {
                                  "content": content}}]}}
    return {"id": job_id, "model": "z-ai/glm-5.3-flash",
            "meta": {"cards": [{"custom_id": "c-0", "board": "b",
                                "task_id": "t1"}]},
            "batch": {"results": [result]}}


def _write(root: Path, sub: str, job: dict):
    d = bq.dirs(root)
    (d[sub] / f"{job['id']}.json").write_text(json.dumps(job))


def test_success_unblocks_comments_and_completes(tmp_path):
    _write(tmp_path, "done", _job("bq-1", content="The answer"))
    calls = []
    recs = bc.consume(
        apply=True, queue_root=tmp_path, ledger_path=tmp_path / "ledger.json",
        run_cli=lambda board, *args: calls.append((board, *args)),
        get_status=lambda b, t: "blocked")
    assert recs[0]["action"] == "applied"
    assert calls[0][:3] == ("b", "unblock", "t1")
    assert calls[1][:3] == ("b", "comment", "t1")
    assert calls[2][:3] == ("b", "complete", "t1")


def test_second_run_is_idempotent(tmp_path):
    _write(tmp_path, "done", _job("bq-1", content="The answer"))
    calls = []
    kw = dict(apply=True, queue_root=tmp_path,
              ledger_path=tmp_path / "ledger.json",
              run_cli=lambda b, *a: calls.append((b, *a)),
              get_status=lambda b, t: "blocked")
    first = bc.consume(**kw)
    second = bc.consume(**kw)
    assert first[0]["action"] == "applied"
    assert second[0]["action"] == "already-applied"
    assert len(calls) == 3


def test_failure_unblocks_and_comments_but_does_not_complete(tmp_path):
    _write(tmp_path, "failed", _job("bq-2", error="model overloaded"))
    calls = []
    recs = bc.consume(
        apply=True, queue_root=tmp_path, ledger_path=tmp_path / "ledger.json",
        run_cli=lambda board, *args: calls.append((board, *args)),
        get_status=lambda b, t: "blocked")
    assert recs[0]["action"] == "failed"
    assert calls[0][:3] == ("b", "unblock", "t1")
    assert calls[1][:3] == ("b", "comment", "t1")
    assert all(c[2] != "complete" for c in calls)


def test_busy_card_is_skipped(tmp_path):
    _write(tmp_path, "done", _job("bq-3", content="The answer"))
    calls = []
    recs = bc.consume(
        apply=True, queue_root=tmp_path, ledger_path=tmp_path / "ledger.json",
        run_cli=lambda b, *a: calls.append((b, *a)),
        get_status=lambda b, t: "running")
    assert recs[0]["action"] == "skipped-busy"
    assert calls == []


def test_extract_result_accepts_string_body():
    job = {"batch": {"results": [{"custom_id": "c-0", "response": {
        "status_code": 200,
        "body": json.dumps({"choices": [{"message": {"content": "ok"}}]})}}]}}
    content, error = bc.extract_result(job, "c-0")
    assert content == "ok" and error is None
