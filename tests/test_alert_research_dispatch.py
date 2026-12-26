#!/usr/bin/env python3
"""Unit tests for alert_research_dispatch (§18). Run:
  python3 -m pytest tests/test_alert_research_dispatch.py -q
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "ard", HERE.parent / "scripts" / "fleet" / "alert_research_dispatch.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ard = _load()
NOW = 2_000_000.0


def test_due_families_respects_concurrency_and_snooze():
    alerts = [{"family": "DISK", "severity": "high", "evidence": "x"},
              {"family": "RAM", "severity": "high", "evidence": "x"},
              {"family": "QUOTA", "severity": "high", "evidence": "x"}]
    st: dict = {}
    due = ard.due_families(alerts, st, NOW, max_concurrent=2)
    assert [a["family"] for a in due] == ["DISK", "RAM"]  # capped at 2

    st2 = {"families": {"DISK": {"status": "open"},
                        "RAM": {"snooze_until": NOW + 100}}}
    due2 = ard.due_families(alerts, st2, NOW, max_concurrent=2)
    assert [a["family"] for a in due2] == ["QUOTA"]


def test_due_families_reenables_after_snooze():
    alerts = [{"family": "DISK", "severity": "high", "evidence": "x"}]
    st = {"families": {"DISK": {"snooze_until": NOW - 1}}}
    assert ard.due_families(alerts, st, NOW, max_concurrent=2)


def test_collect_normalizes_sources(tmp_path, monkeypatch):
    usa = tmp_path / "usa.json"
    usa.write_text(json.dumps({"alerts": {"DISK": {"severity": "critical"},
                                          "CPU": {"severity": None}}}))
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps({"ts": NOW, "action": "freeze", "target": "n1"}) + "\n")
    monkeypatch.setattr(ard, "ALERTS_STATE", usa)
    monkeypatch.setattr(ard, "LEDGER", ledger)
    monkeypatch.setattr(ard, "USAGE_DB", tmp_path / "none.db")
    got = {a["family"] for a in ard.collect(NOW - 10)}
    assert "DISK" in got          # from unified-system-alert
    assert "ARBITER-FREEZE" in got  # from the ledger
    assert "CPU" not in got       # no severity -> not an alert


def test_register_decision_writes_promote_target(tmp_path, monkeypatch):
    monkeypatch.setattr(ard, "DECISIONS_STATE", tmp_path / "decisions_seen.json")
    monkeypatch.setattr(ard, "DECISIONS_CFG", tmp_path / "missing.json")
    monkeypatch.setattr(ard, "NSEC", tmp_path / "missing.nsec")
    did = ard.register_decision("DISK", "t_abc", 2_000_000.0)
    st = json.loads((tmp_path / "decisions_seen.json").read_text())
    assert did in st["items"]
    assert st["items"][did]["item"]["promote"] == {"board": ard.CONSULTANT_BOARD,
                                                   "task": "t_abc"}


def test_resolve_closed_clears_finished_family(tmp_path, monkeypatch):
    import sqlite3
    board = tmp_path / "hermes-orchestration"
    board.mkdir()
    c = sqlite3.connect(board / "kanban.db")
    c.execute("CREATE TABLE tasks (id TEXT, status TEXT)")
    c.execute("INSERT INTO tasks VALUES ('t_abc','done')")
    c.commit(); c.close()
    monkeypatch.setattr(ard, "BOARDS", tmp_path)
    st = {"families": {"DISK": {"status": "open", "task": "t_abc"}}}
    assert ard.resolve_closed(st) == 1
    assert st["families"]["DISK"]["status"] == "resolved"


class _MP:
    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, val):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, val)

    __call__ = setattr

    def undo(self):
        for obj, name, val in reversed(self._undo):
            setattr(obj, name, val)


if __name__ == "__main__":
    import sys
    import tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            args = fn.__code__.co_varnames[:fn.__code__.co_argcount]
            try:
                if "tmp_path" in args:
                    with tempfile.TemporaryDirectory() as d:
                        mp = _MP()
                        fn(Path(d), mp) if "monkeypatch" in args else fn(Path(d))
                        mp.undo()
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
