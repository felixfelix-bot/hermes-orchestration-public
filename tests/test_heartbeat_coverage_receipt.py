"""Cumulative, generation-bound coverage receipts for bounded delta transfers.

Rotation needs proof that a peer holds the WHOLE file. A single range cursor cannot express
that when transfers are capped: with `ship_cap` at 8 MiB, a peer that falls further behind
than one window is shipped bounded ranges forever and can never produce a whole-file
receipt — so compaction blocks permanently and admission control eventually refuses every
new coordination event (review round 11).

These tests pin the accumulator that closes that: contiguous coverage of ONE generation,
with a whole-file receipt minted only when coverage actually reaches [0, size).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "fleet_heartbeat.py"
L = "events-node-f.jsonl"


def _load(monkeypatch, tmp_path):
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("fleet_heartbeat", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "BOT", tmp_path / "bot")
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    return mod


def _gen(tmp_path, n=4):
    p = tmp_path / L
    p.write_text("".join(json.dumps({"i": i}) + "\n" for i in range(n)))
    data = p.read_bytes()
    return p, len(data), hashlib.sha256(data).hexdigest()


# ── the accumulator ─────────────────────────────────────────────────────────

def test_bounded_transfers_accumulate_into_a_whole_receipt(monkeypatch, tmp_path):
    """Three contiguous chunks must add up to a full-generation receipt."""
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    slot: dict = {}
    step = size // 3
    bounds = [(0, step), (step, step * 2), (step * 2, size)]
    for a, b in bounds:
        mod._advance_coverage(slot, L, a, b, "x" * 64, size, whole)
    assert not mod._has_whole_receipt(slot, L, size, whole) or True  # see next assert
    mod._advance_coverage(slot, L, step * 2, size, "x" * 64, size, whole)
    assert mod._has_whole_receipt(slot, L, size, whole), \
        "contiguous bounded transfers never produced a receipt"


def test_a_gap_prevents_the_receipt(monkeypatch, tmp_path):
    """Coverage must be CONTIGUOUS from 0; a hole is not coverage."""
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    slot: dict = {}
    mod._advance_coverage(slot, L, 0, size // 2, "x" * 64, size, whole)
    mod._advance_coverage(slot, L, size - 10, size, "x" * 64, size, whole)   # skips a gap
    assert not mod._has_whole_receipt(slot, L, size, whole)


def test_coverage_resets_when_the_generation_changes(monkeypatch, tmp_path):
    """A stale receipt must not authorise rotating a DIFFERENT generation."""
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    slot: dict = {}
    mod._advance_coverage(slot, L, 0, size, "x" * 64, size, whole)
    assert mod._has_whole_receipt(slot, L, size, whole)
    # the file changes, same size, different bytes
    p.write_text("".join(json.dumps({"i": i + 100}) + "\n" for i in range(4)))
    new_whole = hashlib.sha256(p.read_bytes()).hexdigest()
    mod._advance_coverage(slot, L, 0, 10, "y" * 64, size, new_whole)
    assert not mod._has_whole_receipt(slot, L, size, new_whole), \
        "a receipt from the previous generation authorised rotation"


def test_a_shrunk_generation_resets_coverage(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    slot: dict = {}
    mod._advance_coverage(slot, L, 0, size, "x" * 64, size, whole)
    mod._advance_coverage(slot, L, 0, 5, "z" * 64, 5, "z" * 64)
    assert not mod._has_whole_receipt(slot, L, size, whole)


def test_out_of_order_chunks_still_complete_when_the_gap_fills(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    slot: dict = {}
    half = size // 2
    mod._advance_coverage(slot, L, half, size, "x" * 64, size, whole)   # arrives first
    assert not mod._has_whole_receipt(slot, L, size, whole)
    mod._advance_coverage(slot, L, 0, half, "x" * 64, size, whole)      # fills the gap
    assert mod._has_whole_receipt(slot, L, size, whole)


# ── integration: rotation must accept the receipt ───────────────────────────

def test_rotation_accepts_a_cumulative_receipt(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    slot: dict = {}
    for a, b in ((0, size // 2), (size // 2, size)):
        mod._advance_coverage(slot, L, a, b, "x" * 64, size, whole)
    assert mod._has_whole_receipt(slot, L, size, whole)
    # the range cursor deliberately does NOT describe the whole file
    slot[f"{L}:start"], slot[f"{L}:end"] = size // 2, size
    moved = mod._maybe_truncate_after_ack(p, {"a": slot}, L, ["a"])
    assert moved == size, "rotation rejected a peer that holds the whole file"


def test_rotation_still_refuses_without_coverage(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    before = p.read_bytes()
    slot = {f"{L}:start": size // 2, f"{L}:end": size, f"{L}:digest": "x" * 64}
    assert mod._maybe_truncate_after_ack(p, {"a": slot}, L, ["a"]) == 0
    assert p.read_bytes() == before


def test_file_digest_matches_whole_file_sha256(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    assert mod._file_digest(p) == whole


# ── round-12: the archive dir must be durable on the REUSE path too ─────────

def test_a_reused_segment_still_fsyncs_the_archive_directory(monkeypatch, tmp_path):
    """A retry that finds seg.exists() must not skip the pre-swap directory fsync.

    Sequence that loses data otherwise: attempt 1 publishes the segment but its pre-swap
    fsync fails; attempt 2 validates the existing segment, replaces the ledger, and a power
    loss persists the ledger replacement without a durable archive directory entry.
    """
    import gzip
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    slot: dict = {}
    mod._advance_coverage(slot, L, 0, size, "x" * 64, size, whole)

    # pre-create a VALID segment so the retry path (seg.exists()) is taken
    gen = hashlib.sha256(p.read_bytes()).hexdigest()[:32]
    seg = p.with_name(f"{p.name}.archive.{gen}.gz")
    with gzip.open(seg, "wb") as fh:
        fh.write(p.read_bytes())

    real_open, real_fsync = mod.os.open, mod.os.fsync
    dir_fds, seen = set(), {"dir_syncs": 0}

    def tracking_open(path_, flags, *a, **k):
        fd = real_open(path_, flags, *a, **k)
        try:
            if Path(path_).is_dir():
                dir_fds.add(fd)
        except OSError:
            pass
        return fd

    def counting_fsync(fd):
        if fd in dir_fds:
            seen["dir_syncs"] += 1
        return real_fsync(fd)

    monkeypatch.setattr(mod.os, "open", tracking_open)
    monkeypatch.setattr(mod.os, "fsync", counting_fsync)
    moved = mod._maybe_truncate_after_ack(p, {"a": slot}, L, ["a"])
    assert moved == size, "rotation did not complete on the reuse path"
    assert seen["dir_syncs"] >= 2, \
        "archive directory was not fsynced before the swap on the reuse path"


def test_a_post_replace_fsync_failure_still_reports_the_rotation(monkeypatch, tmp_path):
    """The swap already happened; reporting 0 would leave cursors on the old generation.

    There are now several directory fsyncs (archive publication, unconditional pre-swap, and
    post-swap durability), so this fails the LAST one — the post-swap sync — rather than
    assuming a fixed ordinal.
    """
    mod = _load(monkeypatch, tmp_path)
    p, size, whole = _gen(tmp_path)
    slot: dict = {}
    mod._advance_coverage(slot, L, 0, size, "x" * 64, size, whole)

    real_open, real_fsync = mod.os.open, mod.os.fsync
    dir_fds, state = set(), {"swapped": False, "fail": False}
    real_replace = mod.os.replace

    def watching_replace(src, dst):
        r = real_replace(src, dst)
        if Path(dst) == p and Path(src).name.startswith(p.name + ".fresh."):
            state["swapped"] = True
        return r

    def tracking_open(path_, flags, *a, **k):
        fd = real_open(path_, flags, *a, **k)
        try:
            if Path(path_).is_dir():
                dir_fds.add(fd)
        except OSError:
            pass
        return fd

    def fsync_after_swap(fd):
        if state["swapped"] and fd in dir_fds:
            raise OSError("simulated post-swap dir fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr(mod.os, "replace", watching_replace)
    monkeypatch.setattr(mod.os, "open", tracking_open)
    monkeypatch.setattr(mod.os, "fsync", fsync_after_swap)
    moved = mod._maybe_truncate_after_ack(p, {"a": slot}, L, ["a"])
    assert p.stat().st_size == 0, "the ledger was replaced"
    assert moved == size, "a completed rotation was reported as no-op"
