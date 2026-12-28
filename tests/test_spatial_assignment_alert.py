#!/usr/bin/env python3
"""Tests for spatial_assignment_alert (early misassignment detection)."""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import spatial_assignment_alert as st  # noqa: E402


def test_scan_flags_only_incapable_applicable_cards():
    cards = {"balloon": [
        ("t_ok", "worker-pcb", "todo", "fine"),
        ("t_bad", "worker-balloon", "todo", "spatial on deepseek"),
        ("t_na", "worker-base", "todo", "not spatial"),
    ]}

    def ev(board, tid):
        if tid == "t_ok":
            return {"spatial_capability_applicable": True, "spatial_capability_ok": True}
        if tid == "t_bad":
            return {"spatial_capability_applicable": True,
                    "spatial_capability_ok": False,
                    "spatial_capability_reason": "lane lacks spatial"}
        return {"spatial_capability_applicable": False, "spatial_capability_ok": True}

    out = st.scan(cards, ev)
    assert [m["id"] for m in out] == ["t_bad"]
    assert out[0]["assignee"] == "worker-balloon"
    assert "lacks spatial" in out[0]["reason"]


def test_scan_survives_evaluation_error():
    def ev(board, tid):
        raise RuntimeError("boom")
    out = st.scan({"balloon": [("t1", "w", "todo", "x")]}, ev)
    assert out and "boom" in out[0]["reason"]
    assert out[0]["kind"] == "error"


def test_load_cards_excludes_done_archived_unassigned(tmp_path):
    board = tmp_path / "balloon"
    board.mkdir()
    db = board / "kanban.db"
    c = sqlite3.connect(db)
    c.execute("create table tasks(id text, assignee text, status text, title text)")
    c.executemany("insert into tasks values(?,?,?,?)", [
        ("t1", "worker-pcb", "todo", "keep"),
        ("t2", "worker-pcb", "done", "skip"),
        ("t3", "worker-pcb", "archived", "skip"),
        ("t4", "", "todo", "skip"),
        ("t5", None, "todo", "skip"),
    ])
    c.commit()
    c.close()
    got = st.load_cards("balloon", tmp_path)
    assert [r[0] for r in got] == ["t1"]


def test_park_builds_the_cli_command():
    calls = []

    class R:
        returncode = 0

    def run(argv, **kw):
        calls.append(argv)
        return R()

    rc = st.park("balloon", "t_x", "lane lacks spatial",
                 hermes_bin="/bin/hermes", run=run)
    assert rc == 0
    assert calls[0][:7] == ["/bin/hermes", "kanban", "--board", "balloon",
                            "block", "--kind", "capability"]
    assert calls[0][7] == "t_x"
    assert "spatial_card_on_non_spatial_lane" in calls[0][8]


class _FakeSC:
    @staticmethod
    def load_policy(*a, **k):
        return {}

    @staticmethod
    def scoped_boards(policy):
        return {"balloon"}


class _FakeGE:
    @staticmethod
    def evaluate_task(board, tid):
        return {"spatial_capability_applicable": True,
                "spatial_capability_ok": False,
                "spatial_capability_reason": "lane lacks spatial"}


def test_main_alerts_and_exits_1(monkeypatch, tmp_path, capsys):
    posted = {}

    class _OA:
        @staticmethod
        def post_alert(text, *, topic, cooldown_s=0.0, **_):
            posted["text"] = text
            posted["topic"] = topic
            return "posted"

    monkeypatch.setitem(sys.modules, "operator_alert", _OA)
    monkeypatch.setattr(st, "_load_modules", lambda: (_FakeGE, _FakeSC))
    monkeypatch.setattr(st, "load_cards",
                        lambda b, d=None: [("t_bad", "worker-balloon", "todo", "x")])
    assert st.main(["--json"]) == 1
    assert posted["topic"] == "spatial-assignment-mismatch"
    assert "t_bad" in posted["text"]


def test_main_clean_exits_0(monkeypatch):
    class GE:
        @staticmethod
        def evaluate_task(b, t):
            return {"spatial_capability_applicable": True,
                    "spatial_capability_ok": True}
    monkeypatch.setattr(st, "_load_modules", lambda: (GE, _FakeSC))
    monkeypatch.setattr(st, "load_cards", lambda b, d=None: [("t1", "worker-pcb", "todo", "x")])
    assert st.main(["--json", "--no-alert"]) == 0


def test_park_never_blocks_on_evaluation_error(monkeypatch):
    parked = []
    monkeypatch.setattr(st, "park", lambda b, t, r, **k: parked.append(t) or 0)

    class SC:
        @staticmethod
        def load_policy(*a, **k):
            return {}

        @staticmethod
        def scoped_boards(p):
            return {"balloon"}

    class GE:
        @staticmethod
        def evaluate_task(b, t):
            raise RuntimeError("db read failed")

    monkeypatch.setattr(st, "_load_modules", lambda: (GE, SC))
    monkeypatch.setattr(st, "load_cards", lambda b, d=None: [("t_ok", "worker-pcb", "todo", "x")])
    assert st.main(["--park", "--no-alert", "--json"]) == 1
    assert parked == []  # an evaluation error must never park a card


def test_alert_does_not_claim_parked_on_error(monkeypatch):
    posted = {}

    class OA:
        @staticmethod
        def post_alert(text, *, topic, cooldown_s=0.0, **_):
            posted["text"] = text
            return "posted"

    class SC:
        @staticmethod
        def load_policy(*a, **k):
            return {}

        @staticmethod
        def scoped_boards(p):
            return {"balloon"}

    class GE:
        @staticmethod
        def evaluate_task(b, t):
            raise RuntimeError("db read failed")

    monkeypatch.setitem(sys.modules, "operator_alert", OA)
    monkeypatch.setattr(st, "_load_modules", lambda: (GE, SC))
    monkeypatch.setattr(st, "load_cards", lambda b, d=None: [("t1", "w", "todo", "x")])
    monkeypatch.setattr(st, "park", lambda *a, **k: 0)
    assert st.main(["--park", "--json"]) == 1
    assert "parked" not in posted["text"]
