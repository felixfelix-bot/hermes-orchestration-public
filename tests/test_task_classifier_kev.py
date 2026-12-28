"""Tests for the Kev task classifier and batch-eligibility cache fields."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))
sys.path.insert(0, str(REPO / "scripts" / "engine" / "src"))

import kev_decisions  # noqa: E402
import task_classifier  # noqa: E402


def _response(task_class="plotting", confidence=0.91, batch=0.85):
    return {
        "model": "jaredpalmer/kev-4b-20260924",
        "answers": {
            "task_class": {"type": "choice", "choice": task_class,
                           "confidence": confidence},
            "risk": {"type": "choice", "choice": "code", "confidence": 0.8},
            "review_required": {"type": "noul", "noul": 0.8},
            "batch_eligible": {"type": "noul", "noul": batch},
        },
        "usage": {"input_tokens": 100, "output_tokens": 0, "cost": 0.0000042},
    }


def test_kev_maps_class_and_batch(monkeypatch):
    monkeypatch.setattr(kev_decisions, "decide",
                        lambda *a, **k: _response())
    out = kev_decisions.classify_card(
        {"title": "Plot proteomics figure", "body": "multi-panel chart"},
        {"batch_eligible_threshold": 0.7, "confidence_threshold": 0.6,
         "kev_deterministic_gate": 0, "kev_local_enabled": False,
         "kev_remote_enabled": True})
    assert out is not None
    assert out["task_class"] == "plotting"
    assert out["batch_eligible"] is True
    assert out["batch_confidence"] == 0.85
    assert out["classifier"] == "kev"
    assert out["axes"].get("chart") == "strong"
    assert out["model_version"].endswith("20260924")


def test_batch_threshold_rejects_low_probability(monkeypatch):
    monkeypatch.setattr(kev_decisions, "decide",
                        lambda *a, **k: _response(batch=0.6))
    out = kev_decisions.classify_card(
        {"title": "Write docs"}, {"batch_eligible_threshold": 0.7, "kev_deterministic_gate": 0,
         "kev_local_enabled": False, "kev_remote_enabled": True})
    assert out["batch_eligible"] is False
    assert out["batch_confidence"] == 0.6


def test_low_confidence_uses_deterministic_class(monkeypatch):
    monkeypatch.setattr(kev_decisions, "decide",
                        lambda *a, **k: _response(task_class="coding",
                                                  confidence=0.3,
                                                  batch=0.9))
    out = kev_decisions.classify_card(
        {"title": "Update README docs", "body": "documentation for the new node"},
        {"confidence_threshold": 0.6, "kev_deterministic_gate": 0,
         "kev_local_enabled": False, "kev_remote_enabled": True})
    assert out["task_class"] == "docs"
    assert out["classifier"] == "kev_low_conf"
    # Batch eligibility is still Kev's answer.
    assert out["batch_eligible"] is True


def test_kev_failure_returns_none(monkeypatch):
    monkeypatch.setattr(kev_decisions, "decide", lambda *a, **k: None)
    assert kev_decisions.classify_card(
        {"title": "anything"},
        {"kev_deterministic_gate": 0, "kev_local_enabled": False,
         "kev_remote_enabled": True}) is None


def _old_cache(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("""CREATE TABLE task_classifications (
        board TEXT NOT NULL, task_id TEXT NOT NULL, content_hash TEXT NOT NULL,
        task_class TEXT, risk TEXT, axes_json TEXT, complexity REAL,
        projected_context_tokens INTEGER, estimated_turns INTEGER,
        review_required INTEGER, urgency_prior TEXT, cost_sensitivity TEXT,
        confidence REAL, classifier TEXT, model_version TEXT, status TEXT,
        error TEXT, classified_at REAL,
        PRIMARY KEY (board, task_id, content_hash))""")
    con.commit()
    con.close()


def _row(**over):
    row = {
        "board": "b", "task_id": "t1", "content_hash": "h1",
        "task_class": "coding", "risk": "code", "axes_json": "{}",
        "complexity": 0.1, "projected_context_tokens": 4096,
        "estimated_turns": 1, "review_required": 1, "urgency_prior": None,
        "cost_sensitivity": "normal", "confidence": 0.8,
        "classifier": "test", "model_version": "m", "status": "ok",
        "error": "", "classified_at": 1.0,
        "batch_eligible": 1, "batch_confidence": 0.9,
        "requirements_json": '{"axes": {}}',
    }
    row.update(over)
    return row


def test_cache_migration_and_batch_lookup(tmp_path):
    cache = tmp_path / "classifications.db"
    _old_cache(cache)
    con = sqlite3.connect(cache)
    task_classifier.ensure_cache(con)
    cols = {r[1] for r in con.execute("PRAGMA table_info(task_classifications)")}
    assert {"batch_eligible", "batch_confidence", "requirements_json"} <= cols
    task_classifier.upsert(con, _row())
    con.close()
    got = task_classifier.lookup("b", "t1", cache_db=cache)
    assert got is not None
    assert got["batch_eligible"] == 1
    assert got["batch_confidence"] == 0.9


def test_run_once_writes_batch_eligibility(tmp_path):
    board = tmp_path / "board.db"
    con = sqlite3.connect(board)
    con.execute("""CREATE TABLE tasks (
        id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT,
        status TEXT, skills TEXT, priority INTEGER, urgency TEXT,
        created_at INTEGER)""")
    con.execute("INSERT INTO tasks VALUES ('t1','Write docs','body','w','ready','',0,'',1)")
    con.commit()
    con.close()
    cache = tmp_path / "classifications.db"
    stats = task_classifier.run_once(
        cache_db=cache, boards=[("b", board)], limit=1,
        classifier=lambda card: {
            "task_class": "docs", "risk": "docs", "review_required": False,
            "confidence": 0.9, "classifier": "test", "model_version": "m",
            "axes": {}, "batch_eligible": True, "batch_confidence": 0.88,
            "requirements": {"axes": {}},
        })
    assert stats["written"] == 1
    got = task_classifier.lookup("b", "t1", cache_db=cache)
    assert got["batch_eligible"] == 1
    assert got["batch_confidence"] == 0.88


def test_run_once_normalizes_operator_priority(tmp_path):
    board = tmp_path / "board.db"
    con = sqlite3.connect(board)
    con.execute("""CREATE TABLE tasks (
        id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT,
        status TEXT, skills TEXT, priority INTEGER, urgency TEXT,
        created_at INTEGER)""")
    con.execute("INSERT INTO tasks VALUES "
                "('t1','Urgent fix','body','w','ready','',8,'now',1)")
    con.execute("INSERT INTO tasks VALUES "
                "('t2','Default card','body','w','ready','',8,'',1)")
    con.commit()
    con.close()
    cache = tmp_path / "classifications.db"
    task_classifier.run_once(
        cache_db=cache, boards=[("b", board)], limit=2,
        classifier=lambda card: {
            "task_class": "coding", "risk": "code", "review_required": False,
            "confidence": 0.9, "classifier": "test", "model_version": "m",
            "axes": {}, "batch_eligible": False, "batch_confidence": 0.1,
            "requirements": {"axes": {}},
        })
    urgent = task_classifier.lookup("b", "t1", cache_db=cache)
    default = task_classifier.lookup("b", "t2", cache_db=cache)
    assert urgent["priority"] == 3 and urgent["raw_priority"] == 8
    assert default["priority"] == 2 and default["raw_priority"] == 8
