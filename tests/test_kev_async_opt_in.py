"""Safety boundary: local/hosted Kev are explicit, never implicit classifier work."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT / "scripts" / "fleet", ROOT / "scripts" / "engine" / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import kev_backends as kb  # noqa: E402
import kev_decisions as kd  # noqa: E402
import task_classifier as tc  # noqa: E402


def _response():
    return {
        "model": "kev-test",
        "answers": {
            "task_class": {"choice": "coding", "confidence": 0.9},
            "risk": {"choice": "code"},
            "review_required": {"noul": 0.8},
            "batch_eligible": {"noul": 0.9},
        },
    }


def _ambiguous(monkeypatch):
    monkeypatch.setattr(kd, "_deterministic", lambda card: {
        "task_class": "general", "risk": "docs", "review_required": False,
        "confidence": 0.2, "axes": {},
    })


def test_sync_defaults_and_deployed_policy_exclude_local_kev():
    policy = yaml.safe_load((ROOT / "state/fleet/kev_backends.yaml").read_text())
    for cfg in (kb.DEFAULTS, policy):
        assert cfg["secondary"] == "ollama_cloud"
        assert cfg["fallback_order"] == ["ollama_cloud", "deepseek"]
        assert "kev_local" not in [cfg["secondary"], *cfg["fallback_order"]]
        assert cfg["kev_local"]["url"].startswith("http://127.0.0.1:8009/")


def test_classifier_policy_is_deterministic_and_remote_is_separately_gated():
    cfg = yaml.safe_load((ROOT / "state/fleet/classifier.yaml").read_text())
    assert cfg["kev_enabled"] is False
    assert cfg["kev_local_enabled"] is False
    assert cfg["kev_remote_enabled"] is False


def test_classify_card_makes_no_backend_calls_by_default(monkeypatch):
    _ambiguous(monkeypatch)
    calls = []
    monkeypatch.setattr(kd, "decide_local", lambda *a, **k: calls.append("local"))
    monkeypatch.setattr(kd, "decide", lambda *a, **k: calls.append("remote"))
    assert kd.classify_card({"title": "Ambiguous"}, {"kev_deterministic_gate": 0}) is None
    assert calls == []


def test_disabling_local_does_not_implicitly_enable_hosted_kev(monkeypatch):
    _ambiguous(monkeypatch)
    calls = []
    monkeypatch.setattr(kd, "decide", lambda *a, **k: calls.append("remote") or _response())
    assert kd.classify_card(
        {"title": "Ambiguous"},
        {"kev_deterministic_gate": 0, "kev_local_enabled": False}) is None
    assert calls == []


def test_explicit_local_kev_never_falls_through_to_remote(monkeypatch):
    _ambiguous(monkeypatch)
    calls = []
    monkeypatch.setattr(kd, "decide_local", lambda *a, **k: _response())
    monkeypatch.setattr(kd, "decide", lambda *a, **k: calls.append("remote"))
    out = kd.classify_card(
        {"title": "Ambiguous"},
        {"kev_deterministic_gate": 0, "kev_local_enabled": True,
         "kev_remote_enabled": True})
    assert out and out["task_class"] == "coding"
    assert calls == []


def test_failed_explicit_local_never_falls_through_to_remote(monkeypatch):
    _ambiguous(monkeypatch)
    calls = []
    monkeypatch.setattr(kd, "decide_local", lambda *a, **k: None)
    monkeypatch.setattr(kd, "decide", lambda *a, **k: calls.append("remote") or _response())
    assert kd.classify_card(
        {"title": "Ambiguous"},
        {"kev_deterministic_gate": 0, "kev_local_enabled": True,
         "kev_remote_enabled": True}) is None
    assert calls == []


def test_explicit_remote_kev_remains_available(monkeypatch):
    _ambiguous(monkeypatch)
    monkeypatch.setattr(kd, "decide", lambda *a, **k: _response())
    out = kd.classify_card(
        {"title": "Ambiguous"},
        {"kev_deterministic_gate": 0, "kev_local_enabled": False,
         "kev_remote_enabled": True})
    assert out and out["task_class"] == "coding"


def test_task_classifier_empty_config_does_not_construct_kev_path(tmp_path, monkeypatch):
    board = tmp_path / "board.db"
    con = sqlite3.connect(board)
    con.execute("""CREATE TABLE tasks (
        id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT,
        status TEXT, skills TEXT, priority INTEGER, urgency TEXT,
        created_at INTEGER)""")
    con.execute("INSERT INTO tasks VALUES ('t1','Ambiguous','body','','ready','',0,'',1)")
    con.commit()
    con.close()
    calls = []
    monkeypatch.setattr(kd, "classify_card", lambda *a, **k: calls.append(1))
    stats = tc.run_once(cache_db=tmp_path / "cache.db",
                        boards=[("b", board)], config={})
    assert stats["written"] == 1
    assert calls == []


def test_node-f_is_the_explicit_local_service_opt_in():
    cfg = yaml.safe_load((ROOT / "host_vars/node-f.yml").read_text())
    assert cfg["kanban_kev_local_enabled"] is True
