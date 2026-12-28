"""Explicit, bounded, single-worker local Kev async queue."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "scripts" / "fleet", ROOT / "scripts" / "engine" / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import kev_local_async as qa  # noqa: E402

_REAL_CAPACITY = qa._capacity


@pytest.fixture(autouse=True)
def _isolated_queue_runtime(monkeypatch):
    monkeypatch.setattr(qa, "_capacity", lambda cfg: (True, "ok", {}))
    monkeypatch.setattr(qa.kd, "_log", lambda *a, **k: None)


def _cfg(tmp_path, **overrides):
    cfg = {
        "queue_db": str(tmp_path / "queue.db"),
        "log_path": str(tmp_path / "events.jsonl"),
        "classification_cache_db": str(tmp_path / "classifications.db"),
        "max_queue_depth": 32,
        "max_jobs_per_drain": 4,
        "max_attempts": 3,
        "timeout_s": 60,
        "max_load_per_cpu": 1.5,
        "max_swap_used_pct": 80,
    }
    cfg.update(overrides)
    return cfg


def _card(task_id="t1"):
    return {"board": "b", "id": task_id, "title": "Ambiguous work",
            "body": "Unclear request", "status": "ready", "priority": 0}


def _low_conf(card):
    return {"task_class": "general", "risk": "docs", "review_required": False,
            "confidence": 0.2, "axes": {}}


def _classification_response():
    return {
        "model": "kev-latest",
        "answers": {
            "task_class": {"choice": "coding", "confidence": 0.9},
            "risk": {"choice": "code"},
            "review_required": {"noul": 0.8},
            "batch_eligible": {"noul": 0.9},
        },
    }


def _candidates():
    return [
        {"model": "a", "cost_per_m": 0.01, "score": 10,
         "quality_score": 10, "provider": "test", "band": "standard"},
        {"model": "b", "cost_per_m": 0.02, "score": 10,
         "quality_score": 10, "provider": "test", "band": "standard"},
    ]


def _backend_cfg():
    return {"mode": "ambiguous", "ambiguous_threshold": 0.05,
            "premium_always_llm": False, "prompt_version": "test-v1",
            "cache_ttl_hours": 24}


def test_classification_enqueue_is_ambiguous_only_and_idempotent(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa.kd, "_deterministic", lambda card: {
        "task_class": "coding", "risk": "code", "review_required": False,
        "confidence": 0.99, "axes": {}})
    skipped = qa.enqueue_classification(_card(), config=cfg)
    assert skipped["status"] == "skipped_deterministic"

    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    first = qa.enqueue_classification(_card(), config=cfg)
    duplicate = qa.enqueue_classification(_card(), config=cfg)
    assert first["status"] == "pending"
    assert duplicate["status"] == "pending"
    assert duplicate["job_id"] == first["job_id"]
    assert duplicate["queue_depth"] == 1


def test_queue_depth_cap_applies_backpressure(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, max_queue_depth=1)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    assert qa.enqueue_classification(_card("t1"), config=cfg)["status"] == "pending"
    full = qa.enqueue_classification(_card("t2"), config=cfg)
    assert full["status"] == "backpressure"
    assert full["queue_depth"] == 1


def test_classification_worker_uses_only_local_and_updates_existing_cache(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    local_calls = []
    remote_calls = []

    def local(state, questions, timeout_s):
        local_calls.append(timeout_s)
        return _classification_response()

    monkeypatch.setattr(qa.kd, "decide_local", local)
    monkeypatch.setattr(qa.kd, "decide", lambda *a, **k: remote_calls.append(1))
    queued = qa.enqueue_classification(_card(), config=cfg)
    stats = qa.drain(config=cfg)
    assert stats["done"] == 1 and stats["failed"] == 0
    assert local_calls == [60.0]
    assert remote_calls == []
    got = qa.tc.lookup("b", "t1", cache_db=cfg["classification_cache_db"])
    assert got["task_class"] == "coding"
    assert got["classifier"] == "kev_local_async"
    assert got["batch_eligible"] == 1
    again = qa.enqueue_classification(_card(), config=cfg)
    assert again["status"] == "done" and again["cache_hit"] is True
    assert again["job_id"] == queued["job_id"]
    events = [json.loads(line) for line in Path(cfg["log_path"]).read_text().splitlines()]
    result = next(event for event in events if event["event"] == "result")
    assert result["source"] == "kev_local_async"
    assert result["remote_spend_usd"] == 0.0
    assert result["queue_depth"] == 1
    assert result["latency_ms"] >= 0


def test_worker_skips_under_load_without_calling_kev(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    qa.enqueue_classification(_card(), config=cfg)
    calls = []
    monkeypatch.setattr(qa.kd, "decide_local", lambda *a, **k: calls.append(1))
    monkeypatch.setattr(qa, "_capacity", lambda cfg: (False, "load_high", {"load1": 99}))
    stats = qa.drain(config=cfg)
    assert stats["skipped"] == "load_high"
    assert stats["queue_depth"] == 1
    assert calls == []


def test_model_worker_validates_choice_and_writes_decision_cache(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    backend = _backend_cfg()
    row = {"card_content_hash": "card-hash", "priority": 1,
           "task_class": "coding", "title": "Ambiguous"}
    monkeypatch.setattr(qa.kmp, "DECISION_CACHE", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(qa.kmp, "_DECISION_CACHE", None)
    monkeypatch.setattr(qa.kb, "should_use_llm", lambda candidates, band, cfg: True)
    calls = []

    def local(name, state, questions, backend_cfg, candidates, band_info):
        calls.append((name, backend_cfg["kev_local"]["timeout_s"]))
        return {"model": "kev-latest", "_source": "kev_local",
                "answers": {"best_model": {"choice": "b", "confidence": 0.8}}}

    monkeypatch.setattr(qa.kb, "call_backend", local)
    queued = qa.enqueue_model_decision(row, _candidates(), {"band": "standard"},
                                       tier_name="standard", config=cfg,
                                       backend_config=backend)
    assert queued["status"] == "pending"
    stats = qa.drain(config=cfg)
    assert stats["done"] == 1 and stats["failed"] == 0
    assert calls == [("kev_local", 60.0)]
    records = [json.loads(line) for line in (tmp_path / "decisions.jsonl").read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["key"] == queued["cache_key"]
    assert records[0]["answers"]["best_model"]["choice"] == "b"
    assert records[0]["decision_source"] == "kev_local_async"


def test_unambiguous_model_decision_is_not_enqueued(tmp_path, monkeypatch):
    monkeypatch.setattr(qa.kb, "should_use_llm", lambda *a: False)
    out = qa.enqueue_model_decision(
        {"card_content_hash": "h"}, _candidates(), {"band": "standard"},
        config=_cfg(tmp_path), backend_config=_backend_cfg())
    assert out["status"] == "skipped_deterministic"


def test_failed_jobs_retry_then_fail_closed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, max_attempts=2)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    monkeypatch.setattr(qa.kd, "decide_local", lambda *a, **k: None)
    qa.enqueue_classification(_card(), config=cfg)
    first = qa.drain(config=cfg)
    second = qa.drain(config=cfg)
    assert first["retried"] == 1
    assert second["failed"] == 1
    assert second["queue_depth"] == 0
    con = sqlite3.connect(cfg["queue_db"])
    row = con.execute("SELECT status, attempts FROM jobs").fetchone()
    con.close()
    assert row == ("failed", 2)


def test_invalid_model_choice_fails_without_cache_write(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, max_attempts=1)
    monkeypatch.setattr(qa.kmp, "DECISION_CACHE", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(qa.kmp, "_DECISION_CACHE", None)
    monkeypatch.setattr(qa.kb, "should_use_llm", lambda *a: True)
    monkeypatch.setattr(qa.kb, "call_backend", lambda *a: {
        "answers": {"best_model": {"choice": "not-eligible"}}})
    qa.enqueue_model_decision(
        {"card_content_hash": "h"}, _candidates(), {"band": "standard"},
        config=cfg, backend_config=_backend_cfg())
    stats = qa.drain(config=cfg)
    assert stats["failed"] == 1
    assert not (tmp_path / "decisions.jsonl").exists()


def test_drain_rechecks_capacity_between_jobs(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    qa.enqueue_classification(_card("t1"), config=cfg)
    qa.enqueue_classification(_card("t2"), config=cfg)
    calls = iter([(True, "ok", {}), (True, "ok", {}), (False, "swap_high", {})])
    monkeypatch.setattr(qa, "_capacity", lambda cfg: next(calls))
    stats = qa.drain(config=cfg)
    assert stats["claimed"] == 1
    assert stats["skipped"] == "swap_high"
    assert stats["queue_depth"] == 2


def test_second_drainer_fails_closed_on_lock(tmp_path, monkeypatch):
    import fcntl

    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa, "_capacity", lambda cfg: (True, "ok", {}))
    lock_path = tmp_path / "queue.lock"
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        stats = qa.drain(config=cfg)
    assert stats["skipped"] == "already_running"


def test_status_and_capacity_pressure_branches(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    out = qa.status(cfg)
    assert out["queue_depth"] == 0 and out["jobs"] == {}
    monkeypatch.setattr(qa.os, "getloadavg", lambda: (999.0, 0.0, 0.0))
    allowed, reason, metrics = _REAL_CAPACITY(cfg)
    assert not allowed and reason == "load_high" and metrics["load1"] == 999.0


def test_cli_json_input_status_and_nonzero_retry_result(tmp_path, monkeypatch, capsys):
    config_path = tmp_path / "queue.yaml"
    config_path.write_text(json.dumps(_cfg(tmp_path)))
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(_card()))
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    assert qa._main(["--config", str(config_path),
                     "--enqueue-classification", "@" + str(card_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "pending"
    assert qa._main(["--config", str(config_path), "--status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["queue_depth"] == 1
    monkeypatch.setattr(qa, "drain", lambda cfg: {
        "claimed": 1, "done": 0, "failed": 0, "retried": 1,
        "skipped": "", "queue_depth": 1})
    assert qa._main(["--config", str(config_path), "--drain", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["retried"] == 1
    assert qa._json_arg('{"x": 1}') == {"x": 1}


def test_done_job_requeues_when_classification_cache_was_removed(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    monkeypatch.setattr(qa.kd, "decide_local", lambda *a, **k: _classification_response())
    first = qa.enqueue_classification(_card(), config=cfg)
    assert qa.drain(cfg)["done"] == 1
    Path(cfg["classification_cache_db"]).unlink()
    second = qa.enqueue_classification(_card(), config=cfg)
    assert second["status"] == "pending"
    assert second["job_id"] == first["job_id"]
    assert second["cache_hit"] is False


def test_failed_job_can_be_reenqueued(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, max_attempts=1)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    monkeypatch.setattr(qa.kd, "decide_local", lambda *a, **k: None)
    first = qa.enqueue_classification(_card(), config=cfg)
    assert qa.drain(cfg)["failed"] == 1
    second = qa.enqueue_classification(_card(), config=cfg)
    assert second["job_id"] == first["job_id"]
    assert second["status"] == "pending"
    con = sqlite3.connect(cfg["queue_db"])
    assert con.execute("SELECT attempts FROM jobs").fetchone()[0] == 0
    con.close()


def test_startup_recovers_interrupted_running_job(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    job = qa.enqueue_classification(_card(), config=cfg)
    con = sqlite3.connect(cfg["queue_db"])
    con.execute("UPDATE jobs SET status='running', updated_at=0 WHERE job_id=?", (job["job_id"],))
    con.commit()
    con.close()
    monkeypatch.setattr(qa.kd, "decide_local", lambda *a, **k: _classification_response())
    assert qa.drain(cfg)["done"] == 1


def test_model_enqueue_preserves_backend_identity_for_drain(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    backend = _backend_cfg()
    backend["kev_local"] = {"url": "http://saved", "model": "saved-model"}
    monkeypatch.setattr(qa.kb, "should_use_llm", lambda *a: True)
    monkeypatch.setattr(qa.kmp, "DECISION_CACHE", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(qa.kmp, "_DECISION_CACHE", None)
    seen = []
    monkeypatch.setattr(qa.kb, "load_config", lambda: {"kev_local": {"url": "http://changed"}})
    monkeypatch.setattr(qa.kb, "call_backend", lambda name, state, questions, cfg, *a: (
        seen.append(cfg["kev_local"]), {"answers": {"best_model": {"choice": "a"}}})[1])
    qa.enqueue_model_decision({"card_content_hash": "h"}, _candidates(),
                              {"band": "standard"}, config=cfg,
                              backend_config=backend)
    assert qa.drain(cfg)["done"] == 1
    assert seen == [{"url": "http://saved", "model": "saved-model", "timeout_s": 60.0}]


def test_worker_is_manual_oneshot_and_role_installs_queue_without_timer():
    unit = (ROOT / "systemd/kev-local-async.service").read_text()
    role = (ROOT / "roles/81-kanban-classifier/tasks/main.yml").read_text()
    assert "Type=oneshot" in unit
    assert "--drain" in unit
    assert "[Install]" not in unit
    assert not (ROOT / "systemd/kev-local-async.timer").exists()
    assert "kev_local_async.py" in role
    assert "kev-local-async.service" in role


@pytest.mark.parametrize("terminal", ["done", "failed"])
def test_reactivation_respects_capacity(tmp_path, monkeypatch, terminal):
    cfg = _cfg(tmp_path, max_queue_depth=1)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    old = qa.enqueue_classification(_card("old"), config=cfg)
    with sqlite3.connect(cfg["queue_db"]) as con:
        con.execute("UPDATE jobs SET status=?, attempts=2", (terminal,))
    qa.enqueue_classification(_card("active"), config=cfg)
    assert qa.enqueue_classification(_card("old"), config=cfg)["status"] == "backpressure"
    with sqlite3.connect(cfg["queue_db"]) as con:
        assert con.execute("SELECT status,attempts FROM jobs WHERE job_id=?",
                           (old["job_id"],)).fetchone() == (terminal, 2)


@pytest.mark.parametrize("reactivate", [False, True])
def test_concurrent_producers_share_atomic_capacity(tmp_path, monkeypatch, reactivate):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    cfg = _cfg(tmp_path, max_queue_depth=1)
    # Initialize SQLite before racing independent producer connections.
    qa.status(cfg)
    if reactivate:
        qa._enqueue("model", "old", {}, cfg)
        with sqlite3.connect(cfg["queue_db"]) as con:
            con.execute("UPDATE jobs SET status='failed'")
    barrier = threading.Barrier(8)
    real_depth = qa._depth

    def slow_depth(con):
        import time
        depth = real_depth(con)
        time.sleep(0.02)  # Expose an unprotected read/check/write window.
        return depth

    monkeypatch.setattr(qa, "_depth", slow_depth)

    def produce(i):
        barrier.wait(timeout=10)
        key = "old" if reactivate and i == 0 else str(i)
        return qa._enqueue("model", key, {}, cfg)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(produce, range(8)))
    assert sum(r["status"] == "pending" for r in results) == 1
    assert qa.status(cfg)["queue_depth"] == 1


@pytest.mark.parametrize("failure", ["open", "fsync"])
def test_model_publication_failure_retries_without_memory_cache(tmp_path, monkeypatch, failure):
    cfg = _cfg(tmp_path, max_attempts=2)
    path = tmp_path / "decisions.jsonl"
    if failure == "open":
        path.mkdir()
    else:
        def fail_fsync(fd):
            raise OSError("disk sync failed")
        monkeypatch.setattr(qa.kmp.os, "fsync", fail_fsync)
    monkeypatch.setattr(qa.kmp, "DECISION_CACHE", path)
    monkeypatch.setattr(qa.kmp, "_DECISION_CACHE", {})
    monkeypatch.setattr(qa.kb, "should_use_llm", lambda *a: True)
    monkeypatch.setattr(qa.kb, "call_backend", lambda *a: {
        "answers": {"best_model": {"choice": "a"}}})
    qa.enqueue_model_decision({"card_content_hash": "h"}, _candidates(), {},
                              config=cfg, backend_config=_backend_cfg())
    first = qa.drain(cfg)
    assert first["done"] == 0 and first["retried"] == 1
    assert qa.kmp._DECISION_CACHE == {}
    assert qa.drain(cfg)["failed"] == 1
    with sqlite3.connect(cfg["queue_db"]) as con:
        assert con.execute("SELECT error FROM jobs").fetchone()[0]


def test_classification_publication_failure_retries(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    monkeypatch.setattr(qa.kd, "decide_local", lambda *a, **k: _classification_response())
    qa.enqueue_classification(_card(), config=cfg)
    Path(cfg["classification_cache_db"]).mkdir()
    stats = qa.drain(cfg)
    assert stats["done"] == 0 and stats["retried"] == 1


@pytest.mark.parametrize("during_inference", [False, True])
def test_delayed_old_card_cannot_replace_newer_classification(tmp_path, monkeypatch, during_inference):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(qa.kd, "_deterministic", _low_conf)
    old = qa.enqueue_classification(_card(), config=cfg)
    edited = dict(_card(), title="Edited card")
    new_hash = qa.tc.content_hash(edited["title"], edited["body"])

    def publish_new():
        result = qa.tc.classify_card(edited, classifier=lambda c: _low_conf(c))
        row = dict(result, board="b", task_id="t1", content_hash=new_hash,
                   axes_json="{}", requirements_json="{}", status="ok", error="",
                   classified_at=qa.time.time())
        with sqlite3.connect(cfg["classification_cache_db"]) as con:
            qa.tc.ensure_cache(con)
            qa.tc.upsert(con, row)

    if not during_inference:
        publish_new()

    def local(*a, **k):
        if during_inference:
            publish_new()
        return _classification_response()

    monkeypatch.setattr(qa.kd, "decide_local", local)
    stats = qa.drain(cfg)
    assert stats["done"] == 0
    assert stats["superseded"] == 1
    assert stats["queue_depth"] == 0
    assert qa.tc.lookup("b", "t1", cache_db=cfg["classification_cache_db"])["content_hash"] == new_hash
    with sqlite3.connect(cfg["queue_db"]) as con:
        assert con.execute("SELECT status FROM jobs WHERE job_id=?",
                           (old["job_id"],)).fetchone()[0] == "superseded"
