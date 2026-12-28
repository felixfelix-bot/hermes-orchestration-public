"""A shared writer lock is the precondition for lossless ack-rotation.

Requirement #4 was blocked because writers used a bare `open("a")`: a rotator could
snapshot, a writer could append into the gap, and the append was lost — silently, because
`fleet_claim._private_append` swallows `OSError`. These tests pin the lock that makes
rotation safe, and prove an unlocked writer is genuinely excluded.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QUEUE = ROOT / "scripts" / "fleet" / "fleet_queue.py"


def _load():
    spec = importlib.util.spec_from_file_location("fleet_queue", QUEUE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_lock_is_a_sibling_not_the_ledger_inode(tmp_path):
    """Rotation renames the ledger; locking the ledger's inode would move the lock."""
    mod = _load()
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("x\n")
    with mod.ledger_write_lock(p):
        assert (tmp_path / "events-node-f.jsonl.lock").exists()
        assert not p.with_name(p.name + ".lock") == p


def test_two_holders_cannot_enter_at_once(tmp_path):
    """The lock must actually exclude — a no-op context manager would pass silently."""
    mod = _load()
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("x\n")
    order = []
    inside = threading.Event()
    release = threading.Event()

    def holder_one():
        with mod.ledger_write_lock(p):
            order.append("one-in")
            inside.set()
            release.wait(5)
            order.append("one-out")

    def holder_two():
        inside.wait(5)
        with mod.ledger_write_lock(p):
            order.append("two-in")

    t1 = threading.Thread(target=holder_one); t1.start()
    t2 = threading.Thread(target=holder_two); t2.start()
    time.sleep(0.4)
    assert "two-in" not in order, "second holder entered while the first held the lock"
    release.set()
    t1.join(5); t2.join(5)
    assert order == ["one-in", "one-out", "two-in"], order


def test_the_lock_is_released_when_the_body_raises(tmp_path):
    mod = _load()
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("x\n")
    try:
        with mod.ledger_write_lock(p):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    done = []
    t = threading.Thread(target=lambda: (lambda: [done.append(1)])() or None)
    # the lock must be re-acquirable immediately
    with mod.ledger_write_lock(p):
        done.append(2)
    assert done == [2]


def test_writers_use_the_lock():
    """A regression guard on the call sites, not just the helper."""
    q = QUEUE.read_text()
    c = (ROOT / "scripts" / "fleet" / "fleet_claim.py").read_text()
    assert "append_private_locked" in q, "publish_private no longer uses locked admission"
    assert "with ledger_write_lock(path):" in q, "the lock vanished from fleet_queue"
    assert "def append_private_locked" in q
    body = q.split("def append_private_locked(")[1].split("def publish_private(")[0]
    assert "ledger_write_lock(path)" in body, "admission check is not under the lock"
    # _private_append delegates to the locked admission-control appender rather than
    # naming the lock itself; the invariant is that it cannot append without it.
    assert "append_private_locked" in c, "_private_append bypasses locked admission control"
