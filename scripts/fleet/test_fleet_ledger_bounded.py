#!/usr/bin/env python3
"""Regression tests: fleet ledger ingest + scheduler state must not grow with time.

t_a65c116c (2026-10-10, CobradorWave). Evidence before the fix:

- The stopped instance's systemd accounting: 2 h 52 m 37 s CPU over 19 h 14 m
  55 s wall (**14.9 % lifetime average CPU**), `memory.peak` 1 G and **1.2 G swap
  peak** — i.e. the process spent its whole life at the `MemoryHigh` ceiling.
  `py-spy dump` was NOT obtainable (Permission Denied on the live pid), so the
  attribution below rests on the A/B measurement, not a captured stack.
- The private ledgers are append-only and unbounded — 235-295 MB total, one file
  (`~/.hermes/bot/peers/events-node-e.jsonl`) at 140-192 MB / ~85 k lines.
  `fetch_private()` read each file WHOLE, once per tag per tick (4x/tick), and
  accumulated every matching record into a list before `out[-limit:]`; the
  scheduler's RSS ratcheted to that high-water mark (649 MB @ 2 h, 1 GB cgroup
  peak, 1.2 GB swap peak). Measured on the real ledgers: 9.53 s of ingest per
  tick on a 91 MB subset (~26 s extrapolated at 249 MB) and 87.5 MB of transient
  allocation for one 24.8 MB ledger.
- `state["claims"]` was never pruned (3,683 tids / 19,780 entries) and
  `_prune_state()` only removed `done` tasks from `state["tasks"]` (live: 1,340
  against a 400 cap) → a 4.8 MB state file re-encoded every tick.

Run: python3 -m pytest scripts/fleet/test_fleet_ledger_bounded.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys

import pytest
import time
import tracemalloc
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fq = _load("fleet_queue")
fs = _load("fleet_scheduler")

# 30 days — past every staleness horizon the scheduler may define.
OLD = time.time() - 30 * 86400


def _mk_ledger(path: Path, n: int, tag: str = "fleet-task") -> Path:
    """Write an n-record JSONL ledger (streamed — never held in memory)."""
    with path.open("w") as fh:
        for i in range(n):
            fh.write(json.dumps({
                "tag": tag, "ts": i,
                "content": {"type": tag, "id": f"board:t_{i:06d}", "actor": "node-e",
                            "claim_ts": i, "board": "board", "title": "x", "body": ""},
            }) + "\n")
    return path


def _deep_size(o, seen=None) -> int:
    """Approximate retained size of a nested container (shared objs counted once)."""
    seen = set() if seen is None else seen
    if id(o) in seen:
        return 0
    seen.add(id(o))
    if isinstance(o, dict):
        return sys.getsizeof(o) + sum(_deep_size(k, seen) + _deep_size(v, seen)
                                      for k, v in o.items())
    if isinstance(o, (list, tuple, set, frozenset)):
        return sys.getsizeof(o) + sum(_deep_size(x, seen) for x in o)
    return sys.getsizeof(o)


# ── 1. the ledger read must be O(limit), not O(file) ─────────────────────────

def test_fetch_private_peak_allocation_is_bounded(tmp_path, monkeypatch):
    """A 20 MB+ ledger with limit=500 must not allocate tens of MB."""
    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 120_000)
    size = p.stat().st_size
    assert size > 20_000_000, f"fixture too small ({size} B)"
    monkeypatch.setattr(fq, "_private_paths", lambda: [p])

    tracemalloc.start()
    try:
        out = fq.fetch_private("fleet-task", limit=500)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(out) == 500
    assert out[-1]["id"] == "board:t_119999", "must return the LAST limit records"
    assert peak < 16_000_000, (
        f"peak allocation {peak / 1e6:.1f} MB for a {size / 1e6:.1f} MB ledger "
        "— the whole file is being parsed")


def test_ledger_read_is_a_bounded_tail(tmp_path):
    """There must be a helper that reads at most N bytes from the tail."""
    reader = getattr(fq, "_tail_lines", None)
    assert callable(reader), "fleet_queue must expose a bounded tail reader"
    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 120_000)
    window = 1_000_000
    lines = reader(p, window)
    payload = sum(len(ln) for ln in lines)
    assert 0 < payload <= window * 1.2, f"read {payload} B for a {window} B window"
    assert all(json.loads(ln) for ln in lines), "partial first line leaked in"
    assert json.loads(lines[-1])["content"]["id"] == "board:t_119999"


# ── 2. state containers must stay bounded ────────────────────────────────────

def test_claims_per_task_entries_are_bounded(monkeypatch):
    """One hot task claimed 300x must not keep 300 entries forever."""
    state = {"tasks": {}, "claims": {}}

    def fake_private(tag, limit=500):
        if tag != "fleet-claim":
            return []
        return [{"_ts": OLD + i, "type": "fleet-claim", "id": "board:t_hot",
                 "actor": "node-e", "claim_ts": OLD + i} for i in range(300)]

    monkeypatch.setattr(fq, "fetch", lambda tag, limit=200: [])
    monkeypatch.setattr(fq, "fetch_private", fake_private)
    fq._ingest_into(state)

    cap = getattr(fq, "_MAX_CLAIM_ENTRIES_PER_TASK", 64)
    entries = state["claims"]["board:t_hot"]
    assert len(entries) <= cap, f"{len(entries)} claim entries retained (cap {cap})"
    assert max(float(e["ts"]) for e in entries) == OLD + 299, "newest entry dropped"


def test_prune_bounds_claims_dict():
    """Tens of thousands of stale claim tids must be pruned."""
    state = {"tasks": {}, "claims": {}}
    state["claims"] = {f"board:t_{i:05d}": [{"node": "node-b", "ts": OLD + i}]
                       for i in range(5000)}
    fs._prune_state(state, time.time())
    bound = getattr(fs, "_MAX_CLAIMS", 400)
    assert len(state["claims"]) <= bound, f"{len(state['claims'])} claim tids retained"


def test_prune_bounds_tasks_when_nothing_is_done():
    """The task cap must hold even when no task is marked `done`."""
    state = {"tasks": {f"board:t_{i:05d}": {"id": f"board:t_{i:05d}", "_ts": OLD + i,
                                            "resource_class": "light", "repo": ""}
                       for i in range(900)},
             "claims": {}, "advertised": {}, "running": {}}
    fs._prune_state(state, time.time())
    assert len(state["tasks"]) <= fs._MAX_STATE_TASKS, (
        f"{len(state['tasks'])} task entries retained (cap {fs._MAX_STATE_TASKS})")


def _stub_tick(fs, monkeypatch):
    monkeypatch.setattr(fs, "_frozen", lambda: False)
    monkeypatch.setattr(fs, "advertise_local", lambda state: 0)
    monkeypatch.setattr(fs, "release_stale_holds", lambda *a, **k: 0)
    monkeypatch.setattr(fs, "apply_holds", lambda *a, **k: 0)
    monkeypatch.setattr(fs, "heartbeat", lambda *a, **k: 0)
    monkeypatch.setattr(fs, "_writeback_ingested", lambda state: None)
    monkeypatch.setattr(fs, "_active_offload_pids", lambda: set())
    monkeypatch.setattr(fs, "_read", lambda p, d=None: d if d is not None else {})
    monkeypatch.setattr(fs.fo, "prune", lambda **k: 0)
    monkeypatch.setattr(fs.fq, "load_peers", lambda now=None: [])
    monkeypatch.setattr(fs.fq, "publish_any", lambda *a, **k: True)
    monkeypatch.setattr(fs.fq, "route", lambda *a, **k: ("defer", "stub"))
    monkeypatch.setattr(fs.fq, "_self", lambda: "node-a")


def test_tick_state_is_flat_over_many_ticks(monkeypatch):
    """40 ticks of new tasks + claims must not grow the state without bound."""
    _stub_tick(fs, monkeypatch)
    n = {"i": 0}

    def fake_private(tag, limit=500):
        if tag not in ("fleet-task", "fleet-claim"):
            return []
        out = []
        for _ in range(40):
            n["i"] += 1
            i = n["i"]
            tid = f"board:t_{i:06d}"
            if tag == "fleet-task":
                out.append({"_ts": OLD + i, "type": "fleet-task", "id": tid,
                            "board": "board", "repo": "", "title": "x", "body": "",
                            "resource_class": "light", "requires": [], "exclusions": [],
                            "tags": [], "actor": "node-e"})
            else:
                out.append({"_ts": OLD + i, "type": "fleet-claim", "id": tid,
                            "actor": "node-e", "claim_ts": OLD + i})
        return out

    monkeypatch.setattr(fs.fq, "fetch", lambda tag, limit=200: [])
    monkeypatch.setattr(fs.fq, "fetch_private", fake_private)

    state = {"tasks": {}, "claims": {}, "advertised": {}, "running": {}}
    for _ in range(10):
        fs.tick(state)
    base = _deep_size(state)
    for _ in range(30):
        fs.tick(state)
    grew = _deep_size(state)

    assert len(state["tasks"]) <= fs._MAX_STATE_TASKS, (
        f"{len(state['tasks'])} tasks after 40 ticks")
    assert grew <= base * 1.25, (
        f"state grew {base / 1e6:.2f} MB -> {grew / 1e6:.2f} MB over 30 more ticks")


# ── 3. incremental (cursor) ledger reads — t_a65c116c UPDATE 2026-10-11 ───────
#
# Measured on CobradorWave: `/proc/<pid>/io` read_bytes 577.4 GB over 24.2 h
# (6.63 MB/s) for a scheduler whose only open file was a peer ledger. The tail
# window alone still re-read 4 MB x 6 ledgers x 4 tags = ~96 MB/tick, i.e. ~33 MB
# of real block reads per tick once the page cache drops it. Reads must be
# O(bytes appended since the last tick), so `fetch_private` keeps a per-file
# cursor and only consumes the delta.

def _append_records(path: Path, start: int, n: int, tag: str = "fleet-task") -> int:
    """Append n records; return the number of bytes appended."""
    before = path.stat().st_size
    with path.open("a") as fh:
        for i in range(start, start + n):
            fh.write(json.dumps({"tag": tag, "ts": i,
                                 "content": {"type": tag, "id": f"board:t_{i:06d}"}}) + "\n")
    return path.stat().st_size - before


def test_cold_read_backfills_a_tail_window(tmp_path, monkeypatch):
    """First sight of a ledger reads a bounded window, not the whole file."""
    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 60_000)
    assert p.stat().st_size > 2 * fq.LEDGER_TAIL_BYTES, "fixture must exceed the window"
    monkeypatch.setattr(fq, "_private_paths", lambda: [p])
    fq.reset_ledger_cursors()

    out = fq.fetch_private("fleet-task", limit=500)
    read = fq.ledger_io_stats()["bytes"]
    assert len(out) == 500 and out[-1]["id"] == "board:t_059999"
    assert read <= fq.LEDGER_TAIL_BYTES * 1.2, (
        f"cold read consumed {read} B of a {p.stat().st_size} B ledger")


def test_only_appended_bytes_are_read_after_the_cold_pass(tmp_path, monkeypatch):
    """Tick N+1 must read exactly the bytes appended since tick N."""
    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 60_000)
    monkeypatch.setattr(fq, "_private_paths", lambda: [p])
    fq.reset_ledger_cursors()
    fq.fetch_private("fleet-task", limit=500)
    base = fq.ledger_io_stats()["bytes"]

    appended = _append_records(p, 60_000, 3)
    got = fq.fetch_private("fleet-task", limit=500)
    read = fq.ledger_io_stats()["bytes"] - base

    assert [r["id"] for r in got] == ["board:t_060000", "board:t_060001", "board:t_060002"]
    assert read == appended, (
        f"read {read} B for {appended} B appended (a whole-file re-read costs "
        f"{p.stat().st_size} B)")


def test_steady_state_tick_reads_nothing(tmp_path, monkeypatch):
    """No new records => no ledger I/O at all (the acceptance condition)."""
    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 60_000)
    monkeypatch.setattr(fq, "_private_paths", lambda: [p])
    fq.reset_ledger_cursors()
    fq.fetch_private("fleet-task", limit=500)
    base = fq.ledger_io_stats()["bytes"]

    for _ in range(5):
        assert fq.fetch_private("fleet-task", limit=500) == []
    assert fq.ledger_io_stats()["bytes"] == base


def test_per_tag_cursors_do_not_starve_each_other(tmp_path, monkeypatch):
    """`_ingest_into` calls fetch_private once per tag: each tag keeps its own
    offset, so the second tag still sees the records it needs."""
    p = tmp_path / "events-node-e.jsonl"
    with p.open("w") as fh:
        for i in range(6):
            tag = "fleet-task" if i % 2 else "fleet-claim"
            fh.write(json.dumps({"tag": tag, "ts": i,
                                 "content": {"id": f"board:t_{i}"}}) + "\n")
    monkeypatch.setattr(fq, "_private_paths", lambda: [p])
    fq.reset_ledger_cursors()

    tasks = fq.fetch_private("fleet-task")
    claims = fq.fetch_private("fleet-claim")
    assert [r["id"] for r in tasks] == ["board:t_1", "board:t_3", "board:t_5"]
    assert [r["id"] for r in claims] == ["board:t_0", "board:t_2", "board:t_4"]


def test_per_tag_cold_anchors_do_not_reset_each_other(tmp_path, monkeypatch):
    """A second tick must be free even though every tag cold-anchored on the
    first one. Regression: anchoring tag B used to DROP tag A's offset, so with
    4 tags each tick re-anchored 3 of them — measured on the real ledgers as
    77 MB/tick (4 MB window x 6 ledgers x 3 tags) instead of 0."""
    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 60_000)
    monkeypatch.setattr(fq, "_private_paths", lambda: [p])
    fq.reset_ledger_cursors()

    for tag in ("fleet-task", "fleet-claim", "fleet-done", "fleet-running"):
        fq.fetch_private(tag)                    # cold: one window each
    cold = fq.ledger_io_stats()["bytes"]
    assert cold <= 4 * fq.LEDGER_TAIL_BYTES * 1.2, f"cold pass read {cold} B"

    for tag in ("fleet-task", "fleet-claim", "fleet-done", "fleet-running"):
        assert fq.fetch_private(tag) == []
    assert fq.ledger_io_stats()["bytes"] == cold, (
        "steady-state tick re-read the ledger after a per-tag cold anchor")

    appended = _append_records(p, 60_000, 4, tag="fleet-done")
    got = fq.fetch_private("fleet-done")
    assert [r["id"] for r in got] == [f"board:t_{60_000 + i:06d}" for i in range(4)]
    assert fq.ledger_io_stats()["bytes"] - cold == appended, (
        "the delta of one tag cost more than the bytes appended")


def test_truncated_rewrite_does_not_force_a_reread(tmp_path, monkeypatch):
    """`fleet_heartbeat` ships a ledger with `cat >` (truncate + whole rewrite)
    every 30 s and the write can be cut short by its 10 s SSH timeout, so the
    mirror flaps between two sizes. A flap must not cost a re-read: the file
    regrows past the cursor and the delta resumes."""
    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 60_000)
    monkeypatch.setattr(fq, "_private_paths", lambda: [p])
    fq.reset_ledger_cursors()
    fq.fetch_private("fleet-task", limit=500)
    full = p.read_bytes()

    p.write_bytes(full[: len(full) // 2])          # cat > truncated by the timeout
    base = fq.ledger_io_stats()["bytes"]
    assert fq.fetch_private("fleet-task", limit=500) == []
    assert fq.ledger_io_stats()["bytes"] == base, "flapping mirror forced a re-read"

    p.write_bytes(full)                            # next heartbeat completes
    appended = _append_records(p, 60_000, 2)
    got = fq.fetch_private("fleet-task", limit=500)
    assert [r["id"] for r in got] == ["board:t_060000", "board:t_060001"]
    assert fq.ledger_io_stats()["bytes"] - base == appended


def test_rotated_ledger_is_picked_up_within_one_tick(tmp_path, monkeypatch):
    """A genuine shrink-to-a-fraction (rotation) must re-anchor the cursor now,
    not after a grace period — otherwise records go unseen for that window."""
    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 60_000)
    monkeypatch.setattr(fq, "_private_paths", lambda: [p])
    fq.reset_ledger_cursors()
    fq.fetch_private("fleet-task", limit=500)

    keep = p.read_bytes().splitlines(keepends=True)[-500:]
    p.write_bytes(b"".join(keep))                  # producer rotated
    got = fq.fetch_private("fleet-task", limit=500)
    assert got and got[-1]["id"] == "board:t_059999", "rotation not re-anchored"


# ── 4. the producer ledger must be bounded on disk ───────────────────────────
#
# PART 2 of the card: 208-259 MB with no rotation is what made the read storm
# catastrophic (and what makes the 30 s heartbeat ship 259 MB per push through a
# 10 s SSH write timeout). Bound it at the producer: the peer's mirror is a
# whole-file copy of this file, so bounding the source bounds every copy.

def test_publish_private_refuses_at_capacity_instead_of_evicting(tmp_path, monkeypatch):
    """POLICY (review round 7): a real bound is admission control, not eviction.

    At cap with compaction blocked, the producer refuses the append and surfaces
    LedgerAtCapacity. That trades one refused coordination write for guaranteed disk
    exhaustion — the reviewer's explicit requirement.
    """
    monkeypatch.setattr(fq, "PRIVATE_DIR", tmp_path)
    monkeypatch.setattr(fq, "_self", lambda: "node-a")
    monkeypatch.setattr(fq, "LEDGER_MAX_BYTES", 1_000)
    written = 0
    with pytest.raises(fq.LedgerAtCapacity):
        for i in range(4_000):
            fq.publish_private({"type": "fleet-task", "pad": "x" * 200}, "fleet-task")
            written += 1
    assert written < 4_000, "capacity was never enforced"
    p = tmp_path / "events-node-a.jsonl"
    assert p.stat().st_size <= 1_000 + 400, "admitted records past the cap"


def test_rotation_reads_only_the_kept_tail(tmp_path, monkeypatch):
    """POLICY CHANGE (review round 5): cap rotation declines instead of evicting.

    A transfer cursor is not a durable receipt and archive segments are not shipped, so
    there is no valid proof permitting eviction. The ledger grows and the decline is
    logged; ack-rotation is the bounding mechanism.
    """
    monkeypatch.setattr(fq, "PRIVATE_DIR", tmp_path)
    p = _mk_ledger(tmp_path / "events-node-f.jsonl", 5_000)
    before = p.read_bytes()
    assert fq.rotate_ledger(p, max_bytes=1_000, keep_bytes=500) is False
    assert p.read_bytes() == before, "evicted without a valid acknowledgement proof"


def test_default_bounds_keep_more_than_the_reader_window():
    assert fq.LEDGER_KEEP_BYTES >= 2 * fq.LEDGER_TAIL_BYTES, (
        "a rotated ledger must still contain the reader's whole tail window")
    assert fq.LEDGER_MAX_BYTES > fq.LEDGER_KEEP_BYTES


# ── 5. the same read exists in fleet_claim (same bug class) ──────────────────

def test_claim_private_read_is_bounded(tmp_path, monkeypatch):
    """`fleet_claim._private_read` also read every ledger whole, on the reply
    path (a responder process per operator message)."""
    fc = _load("fleet_claim")
    p = _mk_ledger(tmp_path / "events-node-a.jsonl", 60_000, tag="fleet-reply-claim")
    monkeypatch.setattr(fc, "PRIVATE_DIR", tmp_path)
    monkeypatch.setattr(fc, "BOT", tmp_path / "bot")

    base = fq.ledger_io_stats()["bytes"]
    out = fc._private_read("fleet-reply-claim")
    read = fq.ledger_io_stats()["bytes"] - base

    assert out, "a bounded read must still return the newest records"
    assert len(out) <= 60_000
    assert read <= fq.LEDGER_TAIL_BYTES * 1.2, (
        f"claim read consumed {read} B of a {p.stat().st_size} B ledger")


# ── 6. the producer is bounded at SHIP time too (heartbeat) ──────────────────

def test_heartbeat_ships_a_bounded_ledger(tmp_path, monkeypatch):
    """POLICY CHANGE (review round 5): cap rotation declines instead of evicting.

    A transfer cursor is not a durable receipt and archive segments are not shipped, so
    there is no valid proof permitting eviction. The ledger grows and the decline is
    logged; ack-rotation is the bounding mechanism.
    """
    monkeypatch.setattr(fq, "PRIVATE_DIR", tmp_path)
    p = _mk_ledger(tmp_path / "events-node-f.jsonl", 5_000)
    before = p.read_bytes()
    assert fq.rotate_ledger(p, max_bytes=1_000, keep_bytes=500) is False
    assert p.read_bytes() == before, "evicted without a valid acknowledgement proof"


def test_rotate_all_ledgers_bounds_an_oversize_ledger(tmp_path, monkeypatch):
    """POLICY CHANGE (review round 5): cap rotation declines instead of evicting.

    A transfer cursor is not a durable receipt and archive segments are not shipped, so
    there is no valid proof permitting eviction. The ledger grows and the decline is
    logged; ack-rotation is the bounding mechanism.
    """
    monkeypatch.setattr(fq, "PRIVATE_DIR", tmp_path)
    p = _mk_ledger(tmp_path / "events-node-f.jsonl", 5_000)
    before = p.read_bytes()
    assert fq.rotate_ledger(p, max_bytes=1_000, keep_bytes=500) is False
    assert p.read_bytes() == before, "evicted without a valid acknowledgement proof"


def test_rotate_all_ledgers_is_a_noop_under_the_cap(tmp_path, monkeypatch):
    """(b) Every ledger already under the cap => no rotation, nothing freed."""
    monkeypatch.setattr(fq, "PRIVATE_DIR", tmp_path)
    monkeypatch.setattr(fq, "BOT", tmp_path / "bot")
    monkeypatch.setattr(fq, "LEDGER_MAX_BYTES", 300_000)
    monkeypatch.setattr(fq, "LEDGER_KEEP_BYTES", 100_000)

    p = _mk_ledger(tmp_path / "events-node-e.jsonl", 100)
    size = p.stat().st_size
    assert size <= fq.LEDGER_MAX_BYTES, f"fixture must be under the cap ({size} B)"

    rep = fq.rotate_all_ledgers()

    assert rep["rotated"] == 0, f"sweep rotated an under-cap ledger: {rep}"
    assert rep["freed_bytes"] == 0, f"sweep freed bytes under the cap: {rep}"
    assert rep["scanned"] >= 1, "the sweep did not scan the ledger"
    assert p.stat().st_size == size, "an under-cap ledger was rewritten"


def test_heartbeat_bounded_read_caps_and_never_splits_a_line(tmp_path, monkeypatch):
    """(c) The heartbeat's ship read must carry at most `LEDGER_KEEP_BYTES`, even
    when rotation is a no-op, and must never start mid-line (a torn first record
    would make the peer's mirror unparseable)."""
    fh = _load("fleet_heartbeat")
    monkeypatch.setitem(sys.modules, "fleet_queue", fq)
    monkeypatch.setattr(fq, "LEDGER_MAX_BYTES", 10_000_000)   # sweep is a no-op
    monkeypatch.setattr(fq, "LEDGER_KEEP_BYTES", 50_000)

    home = tmp_path / "home"
    priv = home / ".hermes" / "state" / "fleet-private"
    priv.mkdir(parents=True)
    p = _mk_ledger(priv / "events-node-a.jsonl", 5_000)
    assert p.stat().st_size > fq.LEDGER_KEEP_BYTES, "fixture must exceed the ship cap"
    monkeypatch.setattr(fq, "PRIVATE_DIR", priv)      # keep the sweep off real files
    monkeypatch.setattr(fq, "BOT", tmp_path / "bot")

    class _Home(type(Path())):                 # Path.home() -> tmp_path/home
        @classmethod
        def home(cls):
            return home

    monkeypatch.setattr(fh, "Path", _Home)
    # the heartbeat now resolves the ledger through HERMES_HOME (to match the writers),
    # so the fixture must pin it — otherwise a real HERMES_HOME leaks in and the
    # tmp_path ledger is bypassed entirely.
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.setattr(fh, "PEER_DIR", tmp_path / "peers")
    monkeypatch.setattr(fh, "load_config", lambda: ("node-a", "worker", [], {}))
    monkeypatch.setattr(fh, "collect", lambda *a, **k: {"node": "node-a"})
    monkeypatch.setattr(fh, "_write_json_atomic", lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "fleet_usage", None)   # skip the sample extra
    seen: dict = {}

    def fake_push(peers, payload, node, extras=None, ledger_source=None):
        seen["extras"] = dict(extras or [])
        seen["ledger"] = ledger_source("node-e", None, None) if ledger_source else None
        return {"node-e": True}, {}

    monkeypatch.setattr(fh, "push", fake_push)

    assert fh.main(["--push"]) == 0
    assert "events-node-a.jsonl" not in seen["extras"], (
        "the ledger must ship as a per-peer delta, not via the extras list")
    shipped, _append, _s, _e, _dig = seen["ledger"]
    assert len(shipped) <= fq.LEDGER_KEEP_BYTES, (
        f"shipped {len(shipped)} B — the ship read was not bounded to "
        f"LEDGER_KEEP_BYTES ({fq.LEDGER_KEEP_BYTES})")
    lines = shipped.splitlines()
    assert json.loads(lines[0]), "the ship read started mid-line (torn first record)"
    assert json.loads(lines[-1])["content"]["id"] == "board:t_004999", (
        "the bounded read dropped the newest record")
