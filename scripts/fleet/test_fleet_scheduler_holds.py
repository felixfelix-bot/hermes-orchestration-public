#!/usr/bin/env python3
"""Unit tests for fleet offload hold liveness (D-128 AV-FIX-1 follow-up).

A card held locally for a peer must be released when that peer never acks
(publishes `fleet-running`) within FLEET_HOLD_TTL, and must not be immediately
re-held until the winner proves liveness. Run:
  python3 -m pytest scripts/fleet/test_fleet_scheduler_holds.py -q
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fs = _load("fleet_scheduler")
fq = fs.fq


def _hold_on():
    fs._hold_enabled = lambda: True


def _kanban_ok():
    calls = []

    def fake(args):
        calls.append(list(args))
        return 0, "ok"

    fs._kanban = fake
    return calls


def _state(**kw):
    d = {"advertised": {}, "tasks": {}, "claims": {},
         "running": {}, "hold_denied": {}}
    d.update(kw)
    return d


def _adv(**kw):
    a = {"board": "hermes-orchestration", "task": "t1", "held": None}
    a.update(kw)
    return a


def test_scheduler_card_helper_symbols_defined():
    """Regression (2026-10-09): a refactor dropped `_card_status` /
    `_HOLDABLE_STATUSES` / `_UNBLOCKABLE_STATUSES` while the hold paths still
    called them, so every peer `fleet-scheduler` crash-looped with NameError and
    never accepted offloaded work. Assert the symbols exist here instead of only
    discovering it in production."""
    for sym in ("_card_status", "_card_terminal", "_card_holdable",
                "_HOLDABLE_STATUSES", "_UNBLOCKABLE_STATUSES",
                "_TERMINAL_STATUSES"):
        assert hasattr(fs, sym), f"fleet_scheduler.{sym} is missing"


def test_card_status_reads_board_db(tmp_path):
    """`_card_status` must actually read a card's status from the board DB."""
    import shutil
    _tmp_db(tmp_path, "b", [("t1", "blocked", None, None, None, None),
                            ("t2", "ready", None, None, None, None)])
    orig = fs.HERMES
    fs.HERMES = tmp_path
    try:
        assert fs._card_status("b", "t1") == "blocked"
        assert fs._card_status("b", "t2") == "ready"
        assert fs._card_status("b", "t404") is None
        assert fs._card_status("nope", "t1") is None
        assert fs._card_status("", "t1") is None
    finally:
        fs.HERMES = orig
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_run_env_omits_kanban_task_marker(monkeypatch):
    """Regression (2026-10-09): the offload worker must NOT run in kanban-worker
    mode. With HERMES_KANBAN_TASK exported, `hermes chat` requires a terminal
    board call and exits 78 otherwise; the offload worker ships work and the
    scheduler writes the board back, so every offloaded card ended rc=78 and was
    written back `blocked` (the block-loop)."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_leak")
    env = fs._run_env("t1", "node-f", "run1")
    assert "HERMES_KANBAN_TASK" not in env
    assert env["HERMES_SESSION_ID"] == "fleet:node-f:t1:run1"


def test_active_offload_pids_counts_only_live(tmp_path, monkeypatch):
    """Regression (2026-10-09): the concurrency cap must count LIVE offload
    workers from the lock dir, not just this process's `_running` — a restart
    empties `_running` and otherwise re-spawns up to `cap` more (node-f hit 19
    workers on 8 cores after restarts)."""
    import json
    import os
    locks = tmp_path / ".locks"
    locks.mkdir()
    (locks / "t1.json").write_text(json.dumps({"pid": os.getpid()}))
    (locks / "t2.json").write_text(json.dumps({"pid": 999999999}))  # dead pid
    (locks / "t3.json").write_text(json.dumps({}))                  # no pid
    monkeypatch.setattr(fs.fo, "LOCK_DIR", locks)
    pids = fs._active_offload_pids()
    assert os.getpid() in pids
    assert 999999999 not in pids
    assert len(pids) == 1


def test_worker_argv_prefers_crash_wrapper(tmp_path):
    """When the crash wrapper is present it is used (diagnostics + cap)."""
    orig = fs.WRAPPER
    fs.WRAPPER = tmp_path / "w.sh"
    fs.WRAPPER.write_text("#!/bin/bash\n")
    try:
        argv = fs._worker_argv("worker-heavy", "hi")
        assert argv[0] == "bash"
        assert str(fs.WRAPPER) in argv
        assert argv[-1] == "hi"
    finally:
        fs.WRAPPER = orig


def test_worker_argv_falls_back_to_hermes_without_wrapper(tmp_path):
    """Regression (2026-10-09): a node without the crash wrapper failed every
    offloaded card with rc=127 (`bash: <wrapper>: No such file or directory`)
    which wrote the card back to `blocked`. The scheduler must fall back to the
    real hermes binary so a missing wrapper can never block the fleet."""
    orig = fs.WRAPPER
    fs.WRAPPER = tmp_path / "missing.sh"   # does not exist
    try:
        argv = fs._worker_argv("worker-heavy", "hi")
        assert argv[0] != "bash"
        assert "-p" in argv and argv[argv.index("-p") + 1] == "worker-heavy"
        assert argv[-1] == "hi"
    finally:
        fs.WRAPPER = orig


def test_apply_holds_blocks_and_stamps_ts():
    _hold_on()
    calls = _kanban_ok()
    st = _state(advertised={"b:t1": _adv()})
    assert fs.apply_holds(st, {"b:t1": "node-b"}, now=1000.0) == 1
    info = st["advertised"]["b:t1"]
    assert info["held"] == "node-b" and info["held_ts"] == 1000.0
    assert any("block" in c for c in calls)


def test_release_drops_hold_on_non_blocked_card():
    """A hold on a card that is not blocked/scheduled has nothing to undo.

    `unblock` fails on todo/triage/ready cards, so the hold could never clear
    and retried every tick (2026-09-20: 58 stale node-b holds). Drop it instead.
    """
    _hold_on()
    calls = _kanban_ok()
    st = _state(advertised={"b:t1": _adv(held="node-b", held_ts=1000.0)})
    now = 1000.0 + fs._hold_ttl() + 1
    orig = fs._card_status
    fs._card_status = lambda b, t: "todo"
    try:
        fs.release_stale_holds(st, now=now)
    finally:
        fs._card_status = orig
    assert st["advertised"]["b:t1"]["held"] is None
    assert not any("unblock" in c for c in calls)


def test_release_skipped_before_ttl():
    _hold_on()
    _kanban_ok()
    st = _state(advertised={"b:t1": _adv(held="node-b", held_ts=1000.0)})
    assert fs.release_stale_holds(st, now=1100.0) == 0
    assert st["advertised"]["b:t1"]["held"] == "node-b"


def test_release_stale_hold_when_peer_never_acked():
    _hold_on()
    calls = _kanban_ok()
    st = _state(advertised={"b:t1": _adv(held="node-b", held_ts=1000.0)})
    now = 1000.0 + fs._hold_ttl() + 1
    assert fs.release_stale_holds(st, now=now) == 1
    info = st["advertised"]["b:t1"]
    assert info["held"] is None and "held_ts" not in info
    assert st["hold_denied"]["t1"]["node-b"] > now
    assert any("unblock" in c for c in calls)


def test_release_skipped_while_winner_heartbeats():
    _hold_on()
    _kanban_ok()
    now = 1000.0 + fs._hold_ttl() + 1
    st = _state(advertised={"b:t1": _adv(held="node-b", held_ts=1000.0)},
                running={"t1": {"node": "node-b", "ts": now - 5}})
    assert fs.release_stale_holds(st, now=now) == 0
    assert st["advertised"]["b:t1"]["held"] == "node-b"


def test_released_winner_is_not_immediately_reheld():
    _hold_on()
    _kanban_ok()
    now = 1000.0 + fs._hold_ttl() + 1
    st = _state(advertised={"b:t1": _adv(held=None)},
                hold_denied={"t1": {"node-b": now + fs._hold_ttl()}})
    assert fs.apply_holds(st, {"b:t1": "node-b"}, now=now) == 0
    assert st["advertised"]["b:t1"]["held"] is None


def test_reheld_once_winner_proves_liveness():
    _hold_on()
    _kanban_ok()
    now = 2000.0
    st = _state(advertised={"b:t1": _adv(held=None)},
                hold_denied={"t1": {"node-b": now + fs._hold_ttl()}},
                running={"t1": {"node": "node-b", "ts": now - 5}})
    assert fs.apply_holds(st, {"b:t1": "node-b"}, now=now) == 1
    assert st["advertised"]["b:t1"]["held"] == "node-b"


def test_expired_deny_does_not_reblock_dark_winner():
    """A permanently-dead peer must not be re-held every TTL forever.

    Once a hold has been released for a winner that never acked, an EXPIRED
    deny must not fall through to re-block while the winner stays dark; the
    deny is refreshed instead. (2026-09-20: 58 stale node-b holds churned.)
    """
    _hold_on()
    calls = _kanban_ok()
    now = 1000.0 + 10 * fs._hold_ttl()
    st = _state(advertised={"b:t1": _adv(held=None)},
                hold_denied={"t1": {"node-b": now - 1}})  # deny already expired
    assert fs.apply_holds(st, {"b:t1": "node-b"}, now=now) == 0
    assert st["advertised"]["b:t1"]["held"] is None
    assert st["hold_denied"]["t1"]["node-b"] > now   # refreshed while dark
    assert not any("block" in c for c in calls)


def test_heartbeat_publishes_and_rate_limits():
    sent = []
    fq.publish_any = lambda content, tag, private: (
        sent.append((tag, content)) or True)
    fq._self = lambda: "node-a"
    fs._running.clear()
    fs._last_beat.clear()
    fs._running["t1"] = object()
    st = _state(tasks={"t1": {"private": False}})
    assert fs.heartbeat(st, now=1000.0) == 1
    assert sent[-1][0] == "fleet-running" and sent[-1][1]["actor"] == "node-a"
    assert fs.heartbeat(st, now=1010.0) == 0
    assert fs.heartbeat(st, now=1000.0 + fs._HEARTBEAT_S + 1) == 1
    fs._running.clear()
    fs._last_beat.clear()


def test_fleet_queue_ingests_running_heartbeat():
    mod = fs.fq
    mod.fetch = lambda tag, limit=200: (
        [{"id": "t1", "actor": "node-b", "_ts": 500}] if tag == "fleet-running"
        else [])
    mod.fetch_private = lambda tag, limit=500: []
    st = {"tasks": {}, "claims": {}}
    mod._ingest_into(st)
    assert st["running"]["t1"] == {"node": "node-b", "ts": 500}


def test_evidence_ok_trusts_failure():
    assert fs._evidence_ok(1, time.time(), "t1") is True


def test_evidence_ok_uses_worker_session_store(tmp_path):
    import sqlite3
    prof = tmp_path / "profiles" / "worker-node-b"
    prof.mkdir(parents=True)
    db = prof / "state.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE messages (timestamp REAL)")
    c.execute("INSERT INTO messages VALUES (?)", (1001.0,))
    c.commit(); c.close()
    orig = fs.HERMES
    fs.HERMES = tmp_path
    try:
        # node-b's own usage DB is empty, but the worker session proves real work
        assert fs._evidence_ok(0, 1000.0, "t1", "worker-node-b") is True
        assert fs._evidence_ok(0, 2000.0, "t1", "worker-node-b") is False
    finally:
        fs.HERMES = orig


def test_evidence_ok_fail_open_without_sources(tmp_path):
    orig = fs.HERMES
    fs.HERMES = tmp_path  # no state.db, no usage db
    try:
        assert fs._evidence_ok(0, 1000.0, "t1", "worker-node-b") is True
    finally:
        fs.HERMES = orig


def test_evidence_ok_detects_hollow_completion(tmp_path):
    import sqlite3
    import shutil
    bot = tmp_path / "bot"
    bot.mkdir()
    db = bot / "zai_usage.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE api_calls (ts REAL)")
    c.commit(); c.close()
    orig = fs.HERMES
    fs.HERMES = tmp_path
    try:
        assert fs._evidence_ok(0, 1000.0, "t1") is False  # no calls -> hollow
        c = sqlite3.connect(db)
        c.execute("INSERT INTO api_calls (ts) VALUES (?)", (1001.0,))
        c.commit(); c.close()
        assert fs._evidence_ok(0, 1000.0, "t1") is True
    finally:
        fs.HERMES = orig
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_prune_state_expires_stale_running():
    fs.fo.prune = lambda **k: None
    now = 100000.0
    st = _state(running={"old": {"node": "node-b", "ts": now - fs._hold_ttl() - 10},
                         "fresh": {"node": "node-b", "ts": now - 5}})
    fs._last_beat.clear()
    fs._run_start.clear()
    fs._prune_state(st, now)
    assert "old" not in st["running"] and "fresh" in st["running"]


def test_is_review_task_detection():
    assert fs._is_review_task({"board": "plebeian-pr-reviews"}) is True
    assert fs._is_review_task({"board": "b", "assignee": "worker-reviewer-kimi"}) is True
    assert fs._is_review_task({"board": "b", "tags": ["reviewer:glm"]}) is True
    assert fs._is_review_task({"board": "b", "assignee": "worker-heavy"}) is False
    assert fs._is_review_task({"board": "auditable-voting", "assignee": "worker-base"}) is False


def test_apply_holds_skips_review_tasks():
    """Completion integrity: a review card is never offload-held."""
    _hold_on()
    calls = _kanban_ok()
    st = _state(advertised={
        "b:t1": _adv(board="b", task="t1", assignee="worker-reviewer-kimi"),
        "b:t2": _adv(board="b", task="t2", assignee="worker-heavy"),
    })
    assert fs.apply_holds(st, {"b:t1": "node-b", "b:t2": "node-b"}, now=1000.0) == 1
    assert st["advertised"]["b:t1"]["held"] is None
    assert st["advertised"]["b:t2"]["held"] == "node-b"
    assert not any("t1" in c and "block" in c for c in calls)


def _tmp_db(tmp_path, board, rows):
    """Board DB with the task columns the in-flight guard reads."""
    import sqlite3
    d = tmp_path / "kanban" / "boards" / board
    d.mkdir(parents=True)
    c = sqlite3.connect(d / "kanban.db")
    c.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT,"
              " current_run_id INTEGER, claim_lock TEXT, claim_expires INTEGER,"
              " worker_pid INTEGER)")
    for r in rows:
        c.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?)", r)
    c.commit(); c.close()
    return d / "kanban.db"


def test_db_in_flight_detects_running_and_claimed_rows(tmp_path):
    import os
    import shutil
    _tmp_db(tmp_path, "b", [
        ("t1", "running", 1338, "CobradorWave:2125303", 1789852813, 2125303),
        ("t2", "ready", None, None, None, None),
        ("t3", "blocked", None, None, None, os.getpid()),
        ("t4", "review", 77, None, None, None),
    ])
    orig = fs.HERMES
    fs.HERMES = tmp_path
    try:
        assert fs._db_in_flight("b", "t1", 1000.0) is True    # live run row
        assert fs._db_in_flight("b", "t2", 1000.0) is False   # genuinely queued
        assert fs._db_in_flight("b", "t3", 1000.0) is True    # live worker pid
        assert fs._db_in_flight("b", "t4", 1000.0) is True    # run pointer
        assert fs._db_in_flight("b", "t404", 1000.0) is False  # unknown id
        assert fs._db_in_flight("nope", "t1", 1000.0) is False  # no such DB
    finally:
        fs.HERMES = orig
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_has_local_run_covers_this_nodes_scheduler_runs():
    fs._running["t1"] = object()
    try:
        assert fs._has_local_run({"board": "b", "task": "t1"}, 1000.0) is True
        assert fs._has_local_run({"board": "b", "task": "t2"}, 1000.0) is False
        assert fs._has_local_run({"board": "b"}, 1000.0) is False
    finally:
        fs._running.clear()


def test_apply_holds_skips_card_with_a_live_local_run(tmp_path):
    """t_81cb7a13: holding an IN-FLIGHT card NULLs current_run_id and dead-ends
    the running worker (complete/block/review all refuse afterwards)."""
    import shutil
    _tmp_db(tmp_path, "b", [("t1", "running", 1338, "CobradorWave:2125303",
                             1789852813, 2125303),
                            ("t2", "ready", None, None, None, None)])
    _hold_on()
    calls = _kanban_ok()
    orig = fs.HERMES
    fs.HERMES = tmp_path
    try:
        st = _state(advertised={"b:t1": _adv(board="b", task="t1"),
                                "b:t2": _adv(board="b", task="t2")})
        assert fs.apply_holds(st, {"b:t1": "node-b", "b:t2": "node-b"}, now=1000.0) == 1
        assert st["advertised"]["b:t1"]["held"] is None      # in flight — untouched
        assert st["advertised"]["b:t2"]["held"] == "node-b"    # queued — held
        assert not any("t1" in c and "block" in c for c in calls)
    finally:
        fs.HERMES = orig
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_apply_holds_skips_task_started_by_this_scheduler():
    _hold_on()
    calls = _kanban_ok()
    fs._running["t1"] = object()
    try:
        st = _state(advertised={"b:t1": _adv(board="b", task="t1")})
        assert fs.apply_holds(st, {"b:t1": "node-b"}, now=1000.0) == 0
        assert st["advertised"]["b:t1"]["held"] is None
        assert not any("block" in c for c in calls)
    finally:
        fs._running.clear()


# ── per-node, winner-aware holds (t_dd8ff7ca) ────────────────────────────────
# A local card must only be held for a winner that is demonstrably alive
# (fresh peer health), healthy (no resource breach) and fit. A single saturated
# node must never brake the whole fleet.


def _phealth(node, **kw):
    h = {"node": node, "ts": 1000.0, "load1_per_cpu": 0.1,
         "mem_available_mb": 8000,
         "fit": {"repos": [], "capabilities": [], "max_class": "heavy"}}
    h.update(kw)
    return h


def test_winner_aware_hold_skips_unhealthy_winner():
    _hold_on()
    calls = _kanban_ok()
    st = _state(
        advertised={"b:ta": _adv(board="b", task="ta"),
                    "b:tb": _adv(board="b", task="tb")},
        tasks={"b:ta": {"id": "b:ta"}, "b:tb": {"id": "b:tb"}})
    peers = [_phealth("badnode", load1_per_cpu=20.0),
             _phealth("goodnode")]
    n = fs.apply_holds(st, {"b:ta": "badnode", "b:tb": "goodnode"},
                       now=1000.0, peers=peers)
    assert n == 1
    assert st["advertised"]["b:ta"]["held"] is None
    assert st["advertised"]["b:tb"]["held"] == "goodnode"
    assert not any("ta" in c and "block" in c for c in calls)
    assert st["hold_skipped"]["unhealthy"] >= 1


def test_winner_aware_hold_skips_unfit_winner():
    _hold_on()
    _kanban_ok()
    st = _state(
        advertised={"b:t1": _adv(board="b", task="t1")},
        tasks={"b:t1": {"id": "b:t1", "requires": ["repo:somerepo"]}})
    peers = [_phealth("noderepo", fit={"repos": []})]
    assert fs.apply_holds(st, {"b:t1": "noderepo"}, now=1000.0, peers=peers) == 0
    assert st["advertised"]["b:t1"]["held"] is None
    assert st["hold_skipped"]["unfit"] >= 1


def test_winner_aware_hold_skips_without_fresh_health():
    _hold_on()
    _kanban_ok()
    st = _state(advertised={"b:t1": _adv(board="b", task="t1")},
                tasks={"b:t1": {"id": "b:t1"}})
    assert fs.apply_holds(st, {"b:t1": "ghost"}, now=1000.0, peers=[]) == 0
    assert st["advertised"]["b:t1"]["held"] is None
    assert st["hold_skipped"]["no-health"] >= 1


def test_winner_aware_hold_skips_winner_without_fit_profile():
    """master fit_ok fails closed: an unmaterialized winner (no fit) is unfit."""
    _hold_on()
    _kanban_ok()
    st = _state(advertised={"b:t1": _adv(board="b", task="t1")},
                tasks={"b:t1": {"id": "b:t1"}})
    peers = [{"node": "fresh", "ts": 1000.0, "load1_per_cpu": 0.1,
              "mem_available_mb": 8000}]
    assert fs.apply_holds(st, {"b:t1": "fresh"}, now=1000.0, peers=peers) == 0
    assert st["advertised"]["b:t1"]["held"] is None
    assert st["hold_skipped"]["unfit"] >= 1


def test_winner_aware_hold_allows_healthy_fitting_peer():
    _hold_on()
    _kanban_ok()
    st = _state(advertised={"b:t1": _adv(board="b", task="t1")},
                tasks={"b:t1": {"id": "b:t1"}})
    peers = [_phealth("goodnode")]
    assert fs.apply_holds(st, {"b:t1": "goodnode"}, now=1000.0, peers=peers) == 1
    assert st["advertised"]["b:t1"]["held"] == "goodnode"


def test_legacy_hold_without_peer_data_is_unchanged():
    _hold_on()
    _kanban_ok()
    st = _state(advertised={"b:t1": _adv(board="b", task="t1")},
                tasks={"b:t1": {"id": "b:t1"}})
    assert fs.apply_holds(st, {"b:t1": "node-b"}, now=1000.0) == 1


def test_winner_holdable_flags_mem_breach():
    peers = [_phealth("lowmem", mem_available_mb=100)]
    ok, why = fs._winner_holdable("lowmem", "b:t1",
                                  {"tasks": {"b:t1": {}}}, peers, {}, {})
    assert not ok and "mem" in why


if __name__ == "__main__":
    import sys
    import tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if fn.__code__.co_argcount:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
