#!/usr/bin/env python3
"""Unit tests for fleet_ownership (D-126). Pure functions, temp dirs."""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_ownership as fo  # type: ignore

_PASS = 0


def _tmp():
    fo.BOT = Path(tempfile.mkdtemp())
    fo.LEDGER = fo.BOT / "ownership.json"
    fo.LOCK_DIR = fo.BOT / ".locks"


def check(name, cond):
    global _PASS
    assert cond, f"FAIL {name}"
    _PASS += 1
    print(f"PASS {name}")


def test_lease_blocks_other_node():
    _tmp()
    now = time.time()
    fo.record("t1", "n1", "running", now=now)
    ok, why = fo.can_start("t1", "n2", now=now)
    check("lease_blocks_other_node", (not ok) and "owned-by:n1" in why)
    ok, _ = fo.can_start("t1", "n1", now=now)
    check("owner_can_start", ok)


def test_lease_winner_wins():
    _tmp()
    ok, why = fo.can_start("t2", "n2", lease_winner="n1")
    check("lease_winner_blocks", (not ok) and why == "leased:n1")


def test_stale_running_allows_takeover():
    _tmp()
    now = time.time()
    fo.record("t3", "n1", "running", now=now - 10000)
    ok, _ = fo.can_start("t3", "n2", ttl=3600, now=now)
    check("stale_running_takeover", ok)


def test_lock_exclusive_and_stale():
    _tmp()
    check("lock_first_acquire", fo.acquire_lock("t4", "n1"))
    check("lock_second_node_denied", not fo.acquire_lock("t4", "n2"))
    check("lock_same_node_reacquire", fo.acquire_lock("t4", "n1"))
    p = fo.lock_path("t4")
    d = json.loads(p.read_text())
    d["ts"] = time.time() - 10000
    p.write_text(json.dumps(d))
    check("lock_stale_takeover", fo.acquire_lock("t4", "n2", ttl=3600))


def test_release_frees():
    _tmp()
    fo.acquire_lock("t5", "n1")
    fo.record("t5", "n1", "running")
    fo.release("t5", "n1", "done")
    ok, _ = fo.can_start("t5", "n2")
    check("release_allows_other", ok)
    check("release_removes_lock", not fo.lock_path("t5").exists())


def test_pid_liveness_blocks_duplicate():
    import os
    _tmp()
    check("pid_lock_acquired", fo.acquire_lock("t6", "n1", pid=os.getpid()))
    check("pid_live_blocks_other", not fo.acquire_lock("t6", "n2"))
    check("live_lock_returns_rec", fo.live_lock("t6") is not None)
    # a dead pid is stealable
    fo.set_lock_pid("t6", 999999999)
    check("dead_pid_stealable", fo.acquire_lock("t6", "n2"))
    check("dead_pid_live_lock_none", fo.live_lock("t6") is None or
          json.loads(fo.lock_path("t6").read_text()).get("node") == "n2")


if __name__ == "__main__":
    test_lease_blocks_other_node()
    test_lease_winner_wins()
    test_stale_running_allows_takeover()
    test_lock_exclusive_and_stale()
    test_release_frees()
    test_pid_liveness_blocks_duplicate()
    print(f"\n{_PASS} checks passed")
