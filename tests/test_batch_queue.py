"""Tests for the OpenRouter batch client + background queue."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import batch_queue as bq  # noqa: E402
import openrouter_batch as ob  # noqa: E402


def test_choose_model_cost_aware():
    assert ob.choose_model("background") == ob.DEFAULT_MODEL
    assert ob.choose_model("output_heavy") == ob.OUTPUT_HEAVY_MODEL
    assert ob.choose_model("background", max_tokens=4096) == ob.OUTPUT_HEAVY_MODEL


def test_submit_normalizes_model_and_field_order(monkeypatch):
    captured = {}

    def fake_request(method, url, payload=None, timeout=60.0):
        captured.update(method=method, url=url, payload=payload)
        return 202, {"id": "batch_x", "status": "validating"}

    monkeypatch.setattr(ob, "_request", fake_request)
    body = ob.submit("z-ai/glm-5.3-flash:batch",
                     [{"custom_id": "a", "body": {"messages": []}}])
    assert body["id"] == "batch_x"
    payload = captured["payload"]
    assert payload["model"] == "z-ai/glm-5.3-flash"
    keys = list(payload)
    assert keys[0] == "endpoint" and keys[1] == "model"
    assert keys[-1] == "requests"


def test_load_requests_jsonl(tmp_path):
    path = tmp_path / "jobs.jsonl"
    path.write_text('{"custom_id":"a","messages":[{"role":"user","content":"hi"}]}\n'
                    '{"custom_id":"b","body":{"messages":[]}}\n')
    reqs = ob.load_requests(path)
    assert [r["custom_id"] for r in reqs] == ["a", "b"]
    assert reqs[0]["body"]["messages"][0]["content"] == "hi"


def test_job_lifecycle(tmp_path):
    job_id = bq.enqueue([{"custom_id": "a", "body": {"messages": []}}],
                        model=ob.DEFAULT_MODEL, root=tmp_path)
    calls = {"n": 0}

    def fake_submit(model, requests):
        return {"id": "batch_1", "status": "validating"}

    def fake_get(batch_id):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"id": batch_id, "status": "in_progress"}
        return {"id": batch_id, "status": "completed",
                "request_counts": {"total": 1, "completed": 1, "failed": 0},
                "results": [{"custom_id": "a", "response": {"status_code": 200}}],
                "usage": {"cost": 0.0001}}

    s1 = bq.run_once(root=tmp_path, submit_fn=fake_submit, get_fn=fake_get)
    assert s1["submitted"] == 1 and s1["running"] == 1
    s2 = bq.run_once(root=tmp_path, submit_fn=fake_submit, get_fn=fake_get)
    assert s2["done"] == 1
    done = json.loads((tmp_path / "done" / f"{job_id}.json").read_text())
    assert done["status"] == "completed"
    assert done["batch"]["results"][0]["custom_id"] == "a"


def test_failed_batch_moves_to_failed(tmp_path):
    bq.enqueue([{"custom_id": "a", "body": {"messages": []}}],
               model=ob.DEFAULT_MODEL, root=tmp_path)

    def fake_submit(model, requests):
        return {"id": "batch_fail", "status": "validating"}

    def fake_get(batch_id):
        return {"id": batch_id, "status": "failed",
                "error": {"message": "bad request"}}

    bq.run_once(root=tmp_path, submit_fn=fake_submit, get_fn=fake_get)
    bq.run_once(root=tmp_path, submit_fn=fake_submit, get_fn=fake_get)
    assert list((tmp_path / "failed").glob("*.json"))
