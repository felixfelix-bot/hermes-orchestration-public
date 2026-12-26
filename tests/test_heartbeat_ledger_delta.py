"""The heartbeat must ship only NEW ledger bytes per peer, not the whole history.

Measured 2026-10-18: `fleet-heartbeat.timer` fired every 30 s and `push()` read
`events-<node>.jsonl` in full (9,963,475 B) and copied it to all 6 peers:
    9.96 MB x 6 peers x 120 pushes/h = 7.17 GB/h  (172 GB/day)
over a METERED uplink. The operator burned ~5 GB in one hour.

The ledger is APPEND-ONLY, so a peer that already holds a prefix needs only the
bytes after it. A persisted per-peer cursor turns each push from ~10 MB into ~KB.

Cursor model: `(start, end)` is the LOCAL byte RANGE the remote is believed to
hold, plus sha256 of exactly that range. A bare length is not enough: a bounded
snapshot ships a SUFFIX, so recording its length as a prefix made the cursor
unsatisfiable and forced a full resend forever (review finding 2).

Append requires the REMOTE to prove it holds that range — size AND digest. A size
match alone cannot distinguish "still holds my bytes" from "overwritten at the
same length", and appending onto the latter splices a corrupt ledger (review
finding 1, blocking).
"""
from __future__ import annotations

import hashlib
import json
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "fleet_heartbeat.py"


def _load(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("fleet_heartbeat", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "BOT", tmp_path / "bot")
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    return mod


def _ledger(tmp_path, n_lines=5, line="x" * 100):
    p = tmp_path / "events-node-f.jsonl"
    p.write_text("".join(f'{{"tag":"t{i}","pad":"{line}"}}\n' for i in range(n_lines)))
    return p


def _d(path, start, end):
    with path.open("rb") as fh:
        fh.seek(start)
        return hashlib.sha256(fh.read(end - start)).hexdigest()


def _call(mod, p, cursors, remote_size, remote_digest, ship_cap=8 << 20):
    return mod._ledger_delta(p, peer="node-b", cursors=cursors,
                             remote_size=remote_size,
                             remote_digest=remote_digest, ship_cap=ship_cap)


def _cursor(p, start, end, digest=None):
    return {"node-b": {"events-node-f.jsonl:start": start,
                     "events-node-f.jsonl:end": end,
                     "events-node-f.jsonl:digest": digest or _d(p, start, end)}}


# ── the core delta contract ───────────────────────────────────────────────────

def test_first_push_sends_a_snapshot(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    content, append, start, end, dig = _call(mod, p, {}, None, None)
    assert append is False
    assert content == p.read_text()
    assert (start, end) == (0, p.stat().st_size)
    assert dig == _d(p, start, end)


def test_second_push_sends_only_new_bytes(monkeypatch, tmp_path):
    """THE fix: a peer proven to hold [start:end] gets only the tail."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=5)
    size = p.stat().st_size
    with p.open("a") as fh:
        fh.write('{"tag":"new","pad":"' + "y" * 50 + '"}\n')
    content, append, start, end, dig = _call(mod, p, _cursor(p, 0, size), size,
                                            _d(p, 0, size))
    assert append is True
    assert content == '{"tag":"new","pad":"' + "y" * 50 + '"}\n'
    assert len(content) < 200, "delta must be tiny, not the whole history"
    assert end == p.stat().st_size
    assert dig == _d(p, 0, end)


def test_nothing_new_means_nothing_sent(monkeypatch, tmp_path):
    """An idle tick must cost ZERO ledger bytes."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=5)
    size = p.stat().st_size
    content, append, start, end, _ = _call(mod, p, _cursor(p, 0, size), size,
                                          _d(p, 0, size))
    assert content == ""
    assert (start, end) == (0, size)


# ── splice prevention (review findings 1 and 2, both blocking) ────────────────

def test_remote_overwritten_at_the_same_size_forces_snapshot(monkeypatch, tmp_path):
    """Finding 1: the REMOTE can be corrupted while keeping the same byte count.

    This is the case a size check cannot see and the round-1 fix did not cover:
    the remote reports the right SIZE but a DIFFERENT digest, so its content is
    not ours and appending would splice. Only the remote digest detects it.
    """
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=5)
    size = p.stat().st_size
    foreign = "f" * 64          # remote holds something else of the same length
    content, append, start, end, _ = _call(mod, p, _cursor(p, 0, size), size, foreign)
    assert append is False, "appended onto remote content we could not prove"
    assert content == p.read_text()


def test_unreadable_remote_digest_forces_snapshot(monkeypatch, tmp_path):
    """A failed probe (None) must never be treated as agreement."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=5)
    size = p.stat().st_size
    content, append, _, _, _ = _call(mod, p, _cursor(p, 0, size), size, None)
    assert append is False
    assert content == p.read_text()


def test_local_rotation_then_regrowth_past_the_cursor_forces_snapshot(monkeypatch, tmp_path):
    """Finding 2: rotate, then regrow past the old cursor before the next tick.

    `local_size < end` is NOT the only rotation signal — a fast regrow makes the
    file at least as large as the old cursor, so a size check passes while the
    bytes at that offset come from a DIFFERENT file. The local digest catches it.
    """
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=5)
    old_end = p.stat().st_size
    stale = _cursor(p, 0, old_end)
    p.write_text("".join(f'{{"tag":"r{i}","pad":"{"k"*100}"}}\n' for i in range(9)))
    assert p.stat().st_size > old_end, "fixture must regrow past the cursor"
    content, append, _, _, _ = _call(mod, p, stale, old_end, stale["node-b"]["events-node-f.jsonl:digest"])
    assert append is False, "spliced new-file bytes onto the old remote ledger"
    assert content == p.read_text()


def test_rotated_local_ledger_forces_snapshot(monkeypatch, tmp_path):
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=2)
    stale = _cursor(p, 0, 10_000_000)
    content, append, start, end, _ = _call(mod, p, stale, 10_000_000, "deadbeef" * 8)
    assert append is False
    assert content == p.read_text()
    assert (start, end) == (0, p.stat().st_size)


# ── the snapshot cursor must be SATISFIABLE (review finding 2) ────────────────

def test_capped_snapshot_records_the_range_it_actually_sent(monkeypatch, tmp_path):
    """Finding 2: a capped snapshot ships a SUFFIX, so its cursor is a RANGE.

    Round 1 recorded the sent LENGTH as if the remote held `local[0:length]`,
    which is false for a suffix — the cursor was then unsatisfiable and every
    tick re-sent a full snapshot, so delta shipping never engaged above the cap.
    The stored digest must also describe the range actually sent.
    """
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=200, line="z" * 200)
    size = p.stat().st_size
    content, append, start, end, dig = _call(mod, p, {}, None, None, ship_cap=1000)
    assert append is False
    assert end == size, "the cursor must describe where the snapshot came from"
    assert start > 0, "a capped snapshot starts part-way into the file"
    assert len(content.encode()) == end - start, (
        "cursor range must equal the bytes actually sent")
    assert dig == _d(p, start, end), "digest must cover the range actually sent"
    assert content.endswith("\n") and not content.startswith('"pad"')


def test_capped_snapshot_cursor_enables_a_delta_on_the_next_tick(monkeypatch, tmp_path):
    """The whole point of finding 2's fix: delta must engage after a capped send.

    Simulates the real sequence: snapshot too big for the cap, then new bytes.
    The SECOND push must be a delta, not another full snapshot.
    """
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=200, line="z" * 200)
    c1, a1, s1, e1, d1 = _call(mod, p, {}, None, None, ship_cap=1000)
    assert a1 is False and len(c1.encode()) <= 1000
    cursors = {"node-b": {"events-node-f.jsonl:start": s1,
                        "events-node-f.jsonl:end": e1,
                        "events-node-f.jsonl:digest": d1}}
    with p.open("a") as fh:
        fh.write('{"tag":"fresh"}\n')
    c2, a2, s2, e2, d2 = _call(mod, p, cursors, e1 - s1, d1, ship_cap=1000)
    assert a2 is True, "delta did not engage after a capped snapshot"
    assert c2 == '{"tag":"fresh"}\n'
    assert (s2, e2) == (s1, e1 + len('{"tag":"fresh"}\n'))


def test_a_record_larger_than_the_cap_still_makes_progress(monkeypatch, tmp_path):
    """An over-cap single record must not block this peer forever.

    If the capped read contains no newline, returning "nothing new" keeps the
    SAME cursor, so every later tick rereads the same bytes, finds no newline and
    skips again — the oversized record and every record after it are blocked
    permanently (review finding, blocking). The send must stay bounded AND move
    the cursor.
    """
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=1)
    size = p.stat().st_size
    with p.open("a") as fh:
        fh.write('{"big":"' + "q" * 5_000_000 + '"}\n')
        fh.write('{"tag":"after"}\n')
    content, append, start, end, dig = _call(mod, p, _cursor(p, 0, size), size,
                                             _d(p, 0, size), ship_cap=64_000)
    assert content != "", "an over-cap record blocked the peer (no progress)"
    # INTEGRITY is the contract, not merely byte progress: every shipped line must
    # be a complete JSON record. A partial line is corrupt JSONL, and advancing the
    # cursor past bytes we never sent would lose them permanently.
    assert content.endswith("\n"), "shipped a partial record (no trailing newline)"
    for line in content.splitlines():
        json.loads(line)          # raises if any record was split
    assert end > 0, "cursor did not advance"
    assert dig == _d(p, start, end), "digest must describe the range actually sent"
    # and the whole oversized record must have been shipped, not a fragment
    assert '"big"' in content and "q" * 5_000_000 in content, (
        "the large record was fragmented or dropped")


def test_a_record_above_the_hard_ceiling_is_refused_not_split(monkeypatch, tmp_path):
    """Beyond the pathology guard we refuse rather than corrupt.

    Shipping a fragment is worse than shipping nothing, so the cursor must NOT
    advance and the content must be empty — a loud, safe stall rather than silent
    corruption of the peer's ledger.
    """
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path, n_lines=1)
    size = p.stat().st_size
    with p.open("a") as fh:
        fh.write('{"huge":"' + "q" * 200_000 + '"}\n')
    monkeypatch.setattr(mod, "LEDGER_RECORD_HARD_CEILING", 1024)
    content, append, start, end, _ = _call(mod, p, _cursor(p, 0, size), size,
                                          _d(p, 0, size), ship_cap=64_000)
    assert content == "", "shipped a fragment of an over-ceiling record"
    assert (start, end) == (0, size), "cursor advanced past unsent bytes"


# ── the ceiling must not be defeatable by its own env var (review round 5) ────

@pytest.mark.parametrize("raw,expect_absolute", [
    ("-1", True),        # read(-1) means "to EOF" — an unbounded ship
    ("0", True),         # would refuse every over-cap record forever
    ("-999999", True),
    ("999999999999", True),   # above the absolute max
    ("garbage", True),
    ("", True),
    (None, True),
])
def test_a_bad_ceiling_env_value_falls_back_to_the_absolute_max(monkeypatch, tmp_path,
                                                                raw, expect_absolute):
    """Never trust an environment value to be sane.

    `FLEET_LEDGER_RECORD_CEILING_BYTES=-1` would make `fh.read(-1)` read to EOF and
    ship the entire remaining ledger in one heartbeat, defeating the metered bound
    (review finding, blocking).
    """
    mod = _load(monkeypatch, tmp_path)
    got = mod._clamp_record_ceiling(raw)
    assert got == mod.LEDGER_RECORD_CEILING_ABSOLUTE
    assert got > 0


def test_a_smaller_ceiling_is_honoured(monkeypatch, tmp_path):
    """Lowering the bound must still work — only insane values are clamped."""
    mod = _load(monkeypatch, tmp_path)
    assert mod._clamp_record_ceiling("1024") == 1024


def test_the_configured_constant_is_bounded_at_import_time(monkeypatch, tmp_path):
    """The clamp must apply to the IMPORT-TIME read, not just to a helper call.

    Testing `_clamp_record_ceiling()` directly would pass even if the module
    constant were still built from a raw `int(os.environ.get(...))`, so reimport
    the module with a hostile value and assert the real constant is bounded.
    """
    monkeypatch.setenv("FLEET_LEDGER_RECORD_CEILING_BYTES", "-1")
    mod = _load(monkeypatch, tmp_path)
    assert mod.LEDGER_RECORD_HARD_CEILING == mod.LEDGER_RECORD_CEILING_ABSOLUTE
    assert mod.LEDGER_RECORD_HARD_CEILING > 0

    monkeypatch.setenv("FLEET_LEDGER_RECORD_CEILING_BYTES", "0")
    mod2 = _load(monkeypatch, tmp_path)
    assert mod2.LEDGER_RECORD_HARD_CEILING > 0

    monkeypatch.setenv("FLEET_LEDGER_RECORD_CEILING_BYTES", "1024")
    mod3 = _load(monkeypatch, tmp_path)
    assert mod3.LEDGER_RECORD_HARD_CEILING == 1024
