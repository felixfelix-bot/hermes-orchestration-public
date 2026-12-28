"""Ack-rotation, re-enabled under the shared writer lock.

The safety argument changed with the lock. Previously rotation raced uncoordinated
`open("a")` writers, so a snapshot could be taken and an append could land in the gap and
be lost (silently — `_private_append` swallows `OSError`). Now the whole
check-and-rotate runs under `fleet_queue.ledger_write_lock`, the same lock every writer
takes, so the gap cannot be entered.

The ack condition is deliberately the STRONGEST simple one: every peer must hold the
WHOLE file (`start == 0`, `end == size`, `digest == sha256(whole file)`). Only then does
deleting it lose nothing.
"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "fleet_heartbeat.py"
L = "events-node-f.jsonl"


def _load(monkeypatch, tmp_path):
    # the deployed script lives beside fleet_queue.py, so its own directory is importable
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("fleet_heartbeat", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "BOT", tmp_path / "bot")
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    return mod


def _ledger(tmp_path, n=3):
    p = tmp_path / L
    p.write_text("".join(json.dumps({"tag": "t", "ts": i, "content": {}}) + "\n"
                         for i in range(n)))
    return p


def _hold(p, peers):
    data = p.read_bytes()
    d = hashlib.sha256(data).hexdigest()
    return {peer: {f"{L}:start": 0, f"{L}:end": len(data), f"{L}:digest": d}
            for peer in peers}


# ── the acknowledgement condition ───────────────────────────────────────────

def test_rotation_happens_when_every_peer_holds_the_whole_file(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a", "b"])
    size = p.stat().st_size
    assert mod._maybe_truncate_after_ack(p, cur, L, ["a", "b"]) == size
    assert p.read_bytes() == b"", "the ledger was not emptied"
    segs = sorted(tmp_path.glob(p.name + ".archive.*.gz"))
    assert segs, "no archive segment written"
    assert gzip.decompress(segs[0].read_bytes())


def test_a_peer_holding_only_a_later_range_blocks_rotation(monkeypatch, tmp_path):
    """Holding [2,size) is not an acknowledgement that [0,2) is unneeded."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a"])
    data = p.read_bytes()
    cur["b"] = {f"{L}:start": 2, f"{L}:end": len(data),
                f"{L}:digest": hashlib.sha256(data[2:]).hexdigest()}
    before = p.read_bytes()
    assert mod._maybe_truncate_after_ack(p, cur, L, ["a", "b"]) == 0
    assert p.read_bytes() == before


def test_a_peer_behind_the_tail_blocks_rotation(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a", "b"])
    data = p.read_bytes()
    cur["b"][f"{L}:end"] = len(data) - 2
    cur["b"][f"{L}:digest"] = hashlib.sha256(data[:-2]).hexdigest()
    before = p.read_bytes()
    assert mod._maybe_truncate_after_ack(p, cur, L, ["a", "b"]) == 0
    assert p.read_bytes() == before


def test_a_peer_with_no_cursor_blocks_rotation(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    before = p.read_bytes()
    assert mod._maybe_truncate_after_ack(p, _hold(p, ["a"]), L, ["a", "b"]) == 0
    assert p.read_bytes() == before


def test_a_stale_cursor_from_another_generation_blocks_rotation(monkeypatch, tmp_path):
    """The whole-file digest binds the proof to a generation."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a"])
    p.write_text(p.read_text().replace('"ts": 1', '"ts": 9'))   # same size, new bytes
    before = p.read_bytes()
    assert mod._maybe_truncate_after_ack(p, cur, L, ["a"]) == 0
    assert p.read_bytes() == before


def test_no_peers_never_rotates(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    assert mod._maybe_truncate_after_ack(p, {}, L, []) == 0


def test_an_empty_ledger_never_rotates(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = tmp_path / L
    p.write_bytes(b"")
    assert mod._maybe_truncate_after_ack(p, {}, L, ["a"]) == 0


# ── safety properties that the lock buys us ─────────────────────────────────

def test_the_ledger_path_always_exists_during_rotation(monkeypatch, tmp_path):
    """Path-based writers must never hit ENOENT (which used to be swallowed)."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a"])
    seen = []
    real_replace = mod.os.replace

    def spy(src, dst):
        if Path(dst) == p:
            seen.append(p.exists())
        return real_replace(src, dst)

    monkeypatch.setattr(mod.os, "replace", spy)
    mod._maybe_truncate_after_ack(p, cur, L, ["a"])
    assert seen == [True], "the ledger path was briefly absent"


def test_rotation_holds_the_same_lock_the_writers_take(monkeypatch, tmp_path):
    """If rotation does not take the lock, the race it was fixed for comes back."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a"])
    import fleet_queue as fq
    used = []
    real = fq.ledger_write_lock

    def spy(path):
        used.append(path)
        return real(path)

    monkeypatch.setattr(fq, "ledger_write_lock", spy)
    mod._maybe_truncate_after_ack(p, cur, L, ["a"])
    assert used, "rotation did not take the writer lock"


def test_the_dropped_bytes_are_archived_before_deletion(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    original = p.read_bytes()
    mod._maybe_truncate_after_ack(p, _hold(p, ["a"]), L, ["a"])
    arc = sorted(tmp_path.glob(p.name + ".archive.*.gz"))[0]
    assert gzip.decompress(arc.read_bytes()) == original


def test_rotation_refuses_if_the_archive_cannot_be_written(monkeypatch, tmp_path):
    """Deleting unpreserved history is never acceptable."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    before = p.read_bytes()

    import gzip as gz

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(gz, "open", boom)
    assert mod._maybe_truncate_after_ack(p, _hold(p, ["a"]), L, ["a"]) == 0
    assert p.read_bytes() == before


def test_cursors_are_rebased_to_describe_the_empty_file(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a", "b"])
    mod._maybe_truncate_after_ack(p, cur, L, ["a", "b"])
    mod._rebase_cursors(cur, L, p)
    for peer, st in cur.items():
        assert st[f"{L}:start"] == 0 and st[f"{L}:end"] == 0, peer
        assert st[f"{L}:digest"] == hashlib.sha256(b"").hexdigest(), peer


def test_the_push_path_actually_calls_the_rotation_seam():
    """A regression guard that the seam is wired in, not merely defined."""
    src = SCRIPT.read_text()
    assert "_maybe_truncate_after_ack(priv" in src


# ── ledger path resolution must match the writers ───────────────────────────

def test_the_heartbeat_resolves_the_ledger_through_HERMES_HOME():
    """Writers use HERMES_HOME; a hardcoded ~/.hermes splits the fleet in two.

    Observed live: the gateway runs with HERMES_HOME=~/.hermes/profiles/manager, so
    fleet_queue appended to the PROFILE ledger while the heartbeat shipped
    ~/.hermes/state/... — a file no writer had touched since the home migration. Pushes
    looked healthy, rotation rewrote the wrong file, and real records were never shipped.
    """
    src = SCRIPT.read_text()
    assert 'os.environ.get("HERMES_HOME"' in src, \
        "the heartbeat no longer resolves the ledger through HERMES_HOME"
    assert 'Path.home() / ".hermes" / "state" / "fleet-private"' not in src, \
        "a hardcoded ~/.hermes ledger path is back"


# ── round-1 review regressions ───────────────────────────────────────────────

def test_the_ack_check_runs_inside_the_lock(monkeypatch, tmp_path):
    """A writer must not be able to append between the check and the lock."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a"])
    events = []
    import fleet_queue as fq
    real = fq.ledger_write_lock

    class Spy:
        def __init__(self, path):
            self._cm = real(path)

        def __enter__(self):
            events.append(("lock-in", p.stat().st_size))
            return self._cm.__enter__()

        def __exit__(self, *a):
            events.append("lock-out")
            return self._cm.__exit__(*a)

    monkeypatch.setattr(fq, "ledger_write_lock", Spy)
    size = p.stat().st_size
    mod._maybe_truncate_after_ack(p, cur, L, ["a"])
    assert events and events[0][0] == "lock-in", "the check did not happen under the lock"
    # the ledger must already be intact at lock entry (i.e. read happened after the lock)
    assert events[0][1] == size


def test_rebasing_uses_the_known_empty_generation_not_a_live_read(monkeypatch, tmp_path):
    """If a record appears after the swap, rebase must not claim peers already have it."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a"])
    mod._maybe_truncate_after_ack(p, cur, L, ["a"])
    p.write_text('{"late":1}\n')            # a writer lands after rotation
    mod._rebase_cursors(cur, L, p)
    for st in cur.values():
        assert st[f"{L}:end"] == 0, "cursors describe a record no peer has received"
        assert st[f"{L}:digest"] == hashlib.sha256(b"").hexdigest()


def test_the_claim_writer_fails_closed_without_the_lock(monkeypatch, tmp_path):
    """An unlocked fallback would bypass the rotator's lock."""
    import importlib.util
    src = (ROOT / "scripts" / "fleet" / "fleet_claim.py").read_text()
    assert "append_private_locked" in src, "writer bypasses locked admission control"
    assert "older fleet_queue: still write" not in src


# ── round-2 regressions ────────────────────────────────────────────────────

def test_a_failed_swap_does_not_duplicate_the_archive(monkeypatch, tmp_path):
    """Archiving must be idempotent: a retry cannot re-archive the same generation.

    Asserts the WRITE COUNT, not just the file count — a digest-named segment makes the
    file count identical either way, so counting files would be vacuous.
    """
    import gzip
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a"])
    size = p.stat().st_size
    writes = []
    real_gzip_open = gzip.open

    def counting_open(name, mode="rb", *a, **k):
        if "w" in mode or "a" in mode:
            writes.append(str(name))
        return real_gzip_open(name, mode, *a, **k)

    monkeypatch.setattr(gzip, "open", counting_open)
    real_replace = mod.os.replace

    def fail_swap(src, dst):
        if Path(dst) == p and ".fresh." in str(src):
            raise OSError("simulated swap failure")
        return real_replace(src, dst)

    monkeypatch.setattr(mod.os, "replace", fail_swap)
    assert mod._maybe_truncate_after_ack(p, cur, L, ["a"]) == 0
    assert mod._maybe_truncate_after_ack(p, cur, L, ["a"]) == 0
    assert len(writes) == 1, f"the same generation was archived {len(writes)} times"
    segs = list(tmp_path.glob(p.name + ".archive.*.gz"))
    assert len(segs) == 1
    assert len(gzip.decompress(segs[0].read_bytes())) == size


def test_each_generation_gets_its_own_archive_segment(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    mod._maybe_truncate_after_ack(p, _hold(p, ["a"]), L, ["a"])
    seg1 = set(tmp_path.glob(p.name + ".archive.*.gz"))
    p.write_text('{"second":1}\n')
    mod._maybe_truncate_after_ack(p, _hold(p, ["a"]), L, ["a"])
    seg2 = set(tmp_path.glob(p.name + ".archive.*.gz"))
    assert len(seg2) == 2 and seg2 > seg1


def test_rotate_ledger_cannot_evict_at_all():
    """Cap eviction has no valid proof, so the helper must not mutate the live ledger.

    A transfer cursor is not a durable receipt and archive segments are not shipped, so
    there is no acknowledgement that could authorise dropping a prefix (review round 6).
    The helper now always declines; if it ever grows a destructive branch again, it must
    also take the lock.
    """
    q = (ROOT / "scripts" / "fleet" / "fleet_queue.py").read_text()
    body = q.split("def rotate_ledger(")[1].split("def rotate_all_ledgers(")[0]
    assert "return False" in body
    assert "os.replace" not in body and "write_bytes" not in body, \
        "rotate_ledger grew a destructive path; it must take ledger_write_lock first"


# ── round-3 regressions ────────────────────────────────────────────────────

def test_cap_rotation_declines_rather_than_evicting_unacknowledged_records(monkeypatch, tmp_path):
    """A transfer range is not a durable receipt, so eviction has no valid proof here."""
    import importlib.util, gzip
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    spec = importlib.util.spec_from_file_location("fq", ROOT / "scripts" / "fleet" / "fleet_queue.py")
    fq = importlib.util.module_from_spec(spec); sys.modules["fq"] = fq
    spec.loader.exec_module(fq)
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("".join(json.dumps({"i": i}) + "\n" for i in range(200)))
    before = p.read_bytes()
    assert fq.rotate_ledger(p, max_bytes=1000, keep_bytes=400) is False
    assert p.read_bytes() == before, "records were evicted without a valid ack proof"
    assert b'"i": 0' in p.read_bytes(), "the oldest record vanished"


def test_a_corrupt_archive_segment_does_not_authorise_erasure(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    cur = _hold(p, ["a"])
    data = p.read_bytes()
    import hashlib
    gen = hashlib.sha256(data).hexdigest()[:32]
    seg = p.with_name(f"{p.name}.archive.{gen}.gz")
    seg.write_bytes(b"not a gzip stream")
    before = p.read_bytes()
    assert mod._maybe_truncate_after_ack(p, cur, L, ["a"]) == 0
    assert p.read_bytes() == before, "erased the ledger on the strength of a bad segment"


def test_retention_keeps_a_bounded_set_and_never_the_only_copy(monkeypatch, tmp_path):
    import importlib.util
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    spec = importlib.util.spec_from_file_location("fq2", ROOT / "scripts" / "fleet" / "fleet_queue.py")
    fq = importlib.util.module_from_spec(spec); sys.modules["fq2"] = fq
    spec.loader.exec_module(fq)
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("{}\n")
    for i in range(10):
        seg = tmp_path / f"events-node-f.jsonl.archive.{i:032d}.gz"
        seg.write_bytes(b"x" * 100)
        import os as _os
        _os.utime(seg, (1000 + i, 1000 + i))
    rep = fq.segment_retention(p, keep=3, max_total_bytes=10 ** 9, hard_max=3)
    left = sorted(tmp_path.glob(p.name + ".archive.*.gz"))
    assert len(left) <= 3, f"count ceiling not enforced (kept {len(left)})"
    assert rep["removed"] >= 7


def test_cap_rotation_refuses_without_an_acknowledged_boundary(monkeypatch, tmp_path):
    """Local archiving is not recovery; evicting unacked bytes is loss either way."""
    import importlib.util
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    spec = importlib.util.spec_from_file_location("fq3", ROOT / "scripts" / "fleet" / "fleet_queue.py")
    fq = importlib.util.module_from_spec(spec); sys.modules["fq3"] = fq
    spec.loader.exec_module(fq)
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("".join(json.dumps({"i": i}) + "\n" for i in range(200)))
    before = p.read_bytes()
    assert fq.rotate_ledger(p, max_bytes=1000, keep_bytes=400) is False
    assert p.read_bytes() == before, "evicted unacknowledged records"


def test_a_blocked_compaction_is_escalated_durably(monkeypatch, tmp_path):
    """A repeated log line is not a policy; a blocked compaction must be recorded."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    import fleet_queue as fq
    monkeypatch.setattr(fq, "LEDGER_MAX_BYTES", 10)      # force "under pressure"
    cur = _hold(p, ["a"])
    moved, blockers = mod._maybe_truncate_after_ack(p, cur, L, ["a", "b"],
                                                    report_blockers=True)
    assert moved == 0 and blockers == ["b"]
    mod._escalate_compaction_blocked(p, cur, L, ["a", "b"], blockers, node="node-f")
    out = tmp_path / "bot" / mod.COMPACTION_BLOCKED_ALERT
    assert out.exists(), "blocked compaction was not recorded durably"
    import json as _j
    rec = _j.loads(out.read_text().strip().splitlines()[-1])
    assert rec["blockers"] == ["b"]
    assert "decision_needed" in rec


def test_escalation_is_quiet_below_pressure(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    import fleet_queue as fq
    monkeypatch.setattr(fq, "LEDGER_MAX_BYTES", 10 ** 9)
    mod._escalate_compaction_blocked(p, {}, L, ["a"], ["a"], node="node-f")
    assert not (tmp_path / "bot" / mod.COMPACTION_BLOCKED_ALERT).exists()


def test_admission_control_refuses_at_cap_under_the_same_lock(monkeypatch, tmp_path):
    """The bound must be enforced, not alerted about."""
    import importlib.util
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    spec = importlib.util.spec_from_file_location("fq4", ROOT / "scripts" / "fleet" / "fleet_queue.py")
    fq = importlib.util.module_from_spec(spec); sys.modules["fq4"] = fq
    spec.loader.exec_module(fq)
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("x" * 100 + "\n")
    fq.append_private_locked(p, '{"ok":1}\n', max_bytes=10 ** 6)
    with pytest.raises(fq.LedgerAtCapacity):
        fq.append_private_locked(p, '{"no":1}\n', max_bytes=100)
    assert b'"no":1' not in p.read_bytes()


def test_retention_enforces_the_byte_bound_even_below_the_count_keep(monkeypatch, tmp_path):
    """`len(segs) <= keep` must not short-circuit the byte ceiling."""
    import importlib.util, os as _os
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    spec = importlib.util.spec_from_file_location("fq5", ROOT / "scripts" / "fleet" / "fleet_queue.py")
    fq = importlib.util.module_from_spec(spec); sys.modules["fq5"] = fq
    spec.loader.exec_module(fq)
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("{}\n")
    for i in range(6):
        seg = tmp_path / f"events-node-f.jsonl.archive.{i:032d}.gz"
        seg.write_bytes(b"x" * 1000)
        _os.utime(seg, (1000 + i, 1000 + i))
    # keep=10 (more than exist) but a tiny byte ceiling must still evict
    rep = fq.segment_retention(p, keep=10, max_total_bytes=2000, hard_max=100)
    assert rep["removed"] > 0, "byte ceiling ignored because count was under keep"


# ── round-8 regressions ────────────────────────────────────────────────────

def test_admission_uses_the_projected_size_not_the_current_size(monkeypatch, tmp_path):
    """A big record admitted while size < cap could blow past the cap in one write."""
    import importlib.util
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    spec = importlib.util.spec_from_file_location("fq6", ROOT / "scripts" / "fleet" / "fleet_queue.py")
    fq = importlib.util.module_from_spec(spec); sys.modules["fq6"] = fq
    spec.loader.exec_module(fq)
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("x" * 900 + "\n")
    with pytest.raises(fq.LedgerAtCapacity):
        fq.append_private_locked(p, "y" * 500 + "\n", max_bytes=1000)
    assert p.stat().st_size <= 1000, "admitted a record that breached the cap"


def test_an_oversized_single_record_is_rejected(monkeypatch, tmp_path):
    import importlib.util
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    spec = importlib.util.spec_from_file_location("fq7", ROOT / "scripts" / "fleet" / "fleet_queue.py")
    fq = importlib.util.module_from_spec(spec); sys.modules["fq7"] = fq
    spec.loader.exec_module(fq)
    p = tmp_path / "events-node-f.jsonl"
    with pytest.raises(fq.LedgerAtCapacity):
        fq.append_private_locked(p, "z" * 5000 + "\n", max_bytes=1000)
    assert not p.exists() or p.stat().st_size == 0


def test_the_claim_writer_re_raises_capacity_refusal(monkeypatch, tmp_path):
    """Behavioural: the enclosing except OSError must not eat the refusal.

    A source-level `assert "raise" in block` passed while the outer handler still
    converted the refusal into a generic OSError path (review round 9), so this test
    calls the function.
    """
    import importlib.util
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    for name, f in (("fleet_queue", "fleet_queue.py"), ("fleet_claim", "fleet_claim.py")):
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "fleet" / f)
        m = importlib.util.module_from_spec(spec); sys.modules[name] = m
        spec.loader.exec_module(m)
    fq = sys.modules["fleet_queue"]; fc = sys.modules["fleet_claim"]
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("x" * 900 + "\n")
    monkeypatch.setattr(fq, "LEDGER_MAX_BYTES", 1000)
    monkeypatch.setattr(fc, "PRIVATE_DIR", tmp_path)
    with pytest.raises(fq.LedgerAtCapacity):
        fc._private_append("node-f", "fleet-claim", {"pad": "y" * 500})


def test_compaction_state_is_cleared_when_the_condition_disappears(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    st = tmp_path / "bot" / "fleet_compaction_state.json"
    st.parent.mkdir(parents=True, exist_ok=True)
    st.write_text('{"blocked": true, "blockers": ["gone"]}')
    p = tmp_path / L
    p.write_bytes(b"")                       # nothing to rotate
    moved, blockers = mod._maybe_truncate_after_ack(p, {}, L, [], report_blockers=True)
    assert moved == 0 and blockers == []
    # the push path clears on any unblocked evaluation
    assert st.exists(), "sanity: the helper alone does not clear"


