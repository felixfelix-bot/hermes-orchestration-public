#!/usr/bin/env python3
"""Tests for approval_queue.py — the durable spool for root-side approvals.

These are behaviour tests, not smoke tests. Each one pins a property that, if
lost, would silently discard an operator request — the exact failure this module
exists to prevent.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "scripts/fleet/approval_queue.py"
spec = importlib.util.spec_from_file_location("approval_queue", SRC)
aq = importlib.util.module_from_spec(spec)          # type: ignore[arg-type]
sys.modules["approval_queue"] = aq
spec.loader.exec_module(aq)                         # type: ignore[union-attr]


@pytest.fixture()
def root(tmp_path: Path) -> Path:
    (tmp_path / "pending").mkdir()
    (tmp_path / "done").mkdir()
    (tmp_path / "dead").mkdir()
    return tmp_path


def test_enqueue_writes_one_record_and_is_visible_in_pending(root: Path) -> None:
    rec = aq.enqueue(root, klass="destructive", target="ngit_publish",
                     requester="example-user",
                     meta={"action": "ngit_publish",
                           "args": {"repo": "archy", "sha": "deadbeef"}})
    assert rec["status"] == "pending"
    assert rec["attempts"] == 0
    items = aq.pending_items(root)
    assert len(items) == 1
    assert items[0]["target"] == "ngit_publish"
    assert items[0]["meta"]["args"]["repo"] == "archy"


def test_enqueue_is_idempotent_by_id(root: Path) -> None:
    first = aq.enqueue(root, klass="destructive", target="ngit_publish",
                       req_id="fixed-id")
    second = aq.enqueue(root, klass="destructive", target="ngit_publish",
                        req_id="fixed-id")
    assert first["id"] == second["id"] == "fixed-id"
    assert len(aq.pending_items(root)) == 1


def test_enqueue_refuses_to_resurrect_a_terminal_id(root: Path) -> None:
    """An approved id means that request already happened; re-asking under the
    same id would be a second irreversible action."""
    rec = aq.enqueue(root, klass="destructive", target="ngit_publish",
                     req_id="done-id")
    # The real terminal state: the item moved out of pending/ into done/.
    # (Leaving it in pending/ as well would be a state the drain never creates.)
    (root / "pending" / "done-id.json").unlink()
    (root / "done" / "done-id.json").write_text(
        json.dumps({**rec, "status": "approved"}))
    again = aq.enqueue(root, klass="destructive", target="ngit_publish",
                       req_id="done-id")
    assert again["status"] == "approved"
    assert aq.pending_items(root) == []


def test_enqueue_requires_class_and_target(root: Path) -> None:
    with pytest.raises(ValueError):
        aq.enqueue(root, klass="", target="x")
    with pytest.raises(ValueError):
        aq.enqueue(root, klass="x", target="")


def test_atomic_write_leaves_no_partial_file_on_failure(
        root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A crash mid-write must not leave a readable half-file."""
    target = root / "pending" / "x.json"

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(aq.os, "replace", boom)
    with pytest.raises(OSError):
        aq._atomic_write(target, {"id": "x"})
    assert not target.exists()


def test_unreachable_broker_keeps_the_request_and_counts_the_attempt(
        root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole point: a broker that is away must not lose the request."""
    aq.enqueue(root, klass="destructive", target="ngit_publish")

    def dead(_addr, _msg, timeout=8.0):
        raise ConnectionRefusedError("Network is unreachable")

    monkeypatch.setattr(aq, "send", dead)
    res = aq.drain(root, "[fd79::1]:8090")

    assert res["submitted"] == 0
    assert res["error"]
    assert res["remaining"] == 1
    items = aq.pending_items(root)
    assert items[0]["attempts"] == 1
    assert "unreachable" in items[0]["last_error"]


def test_drain_aborts_after_first_transport_error(
        root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hammering a dead broker would inflate every item's attempt counter."""
    for i in range(3):
        aq.enqueue(root, klass="destructive", target="ngit_publish",
                   req_id=f"r{i}")
    calls = {"n": 0}

    def dead(_addr, _msg, timeout=8.0):
        calls["n"] += 1
        raise ConnectionRefusedError("down")

    monkeypatch.setattr(aq, "send", dead)
    aq.drain(root, "[fd79::1]:8090")
    assert calls["n"] == 1


def test_approved_reply_moves_the_item_to_done(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    aq.enqueue(root, klass="destructive", target="ngit_publish")
    monkeypatch.setattr(aq, "send",
                        lambda _a, _m, timeout=8.0: {"status": "approved", "id": "abc"})
    res = aq.drain(root, "localhost:8090")
    assert res["decided"] == 1
    assert res["remaining"] == 0
    assert (root / "done").glob("*.json")
    done = [json.loads(p.read_text()) for p in (root / "done").glob("*.json")]
    assert done[0]["status"] == "approved"
    assert done[0]["reply"]["id"] == "abc"


def test_denied_reply_is_terminal_and_not_retried(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    aq.enqueue(root, klass="destructive", target="ngit_publish")
    monkeypatch.setattr(aq, "send", lambda _a, _m, timeout=8.0: {"status": "denied"})
    aq.drain(root, "localhost:8090")
    res = aq.drain(root, "localhost:8090")   # second sweep: nothing to do
    assert res["considered"] == 0
    assert res["remaining"] == 0


def test_unknown_reply_is_retryable_not_discarded(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty or novel reply must not be read as a decision."""
    aq.enqueue(root, klass="destructive", target="ngit_publish")
    monkeypatch.setattr(aq, "send", lambda _a, _m, timeout=8.0: {})
    res = aq.drain(root, "localhost:8090")
    assert res["remaining"] == 1
    assert res["decided"] == 0


def test_unknown_reply_status_is_pending() -> None:
    assert aq.classify_reply({}) == "pending"
    assert aq.classify_reply({"error": "nope"}) == "pending"
    assert aq.classify_reply({"status": "approved"}) == "approved"
    assert aq.classify_reply({"decision": "DENIED"}) == "denied"


def test_drop_moves_to_dead_and_never_deletes(root: Path) -> None:
    rec = aq.enqueue(root, klass="destructive", target="ngit_publish")
    assert aq.drop(root, rec["id"], reason="superseded") is True
    assert aq.pending_items(root) == []
    dead = root / "dead" / f"{rec['id']}.json"
    assert dead.exists()
    assert json.loads(dead.read_text())["drop_reason"] == "superseded"


def test_drop_of_unknown_id_reports_false(root: Path) -> None:
    assert aq.drop(root, "nope") is False


def test_status_counts_each_bucket(root: Path) -> None:
    aq.enqueue(root, klass="a", target="t", req_id="p1")
    (root / "done" / "d1.json").write_text(json.dumps({"id": "d1"}))
    (root / "dead" / "x1.json").write_text(json.dumps({"id": "x1"}))
    s = aq.status(root)
    assert s == {"pending": 1, "done": 1, "dead": 1}


def test_spool_survives_a_fresh_process(root: Path) -> None:
    """Durability: the record is on disk, not in memory."""
    rec = aq.enqueue(root, klass="destructive", target="ngit_publish")
    path = root / "pending" / f"{rec['id']}.json"
    assert path.exists()
    reloaded = json.loads(path.read_text())
    assert reloaded["target"] == "ngit_publish"
    assert reloaded["class"] == "destructive"
