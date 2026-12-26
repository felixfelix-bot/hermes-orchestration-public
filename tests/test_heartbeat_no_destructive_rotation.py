"""Behavioural proof that the push path leaves the ledger intact.

An earlier version of this file asserted things like `"os.replace" not in block` — a
source-shape check. The reviewer correctly called that tautological: it never ran the
code, so a destructive call reached through an alias, another function, or a moved block
would pass. These tests EXECUTE the push path.

Requirement "truncate after ack" is deliberately NOT shipped: every lossless variant
needs the ledger WRITERS to share a lock, and they do not
(`fleet_claim._private_append` uses plain `open("a")` and swallows `OSError`).
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "fleet_heartbeat.py"


def _load(monkeypatch, tmp_path):
    sys.path.insert(0, str(SCRIPT.parent))   # deployed script sits beside fleet_queue.py
    spec = importlib.util.spec_from_file_location("fleet_heartbeat", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "BOT", tmp_path / "bot")
    (tmp_path / "bot").mkdir(parents=True, exist_ok=True)
    return mod


def _ledger(tmp_path, n=4):
    d = tmp_path / "priv"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "events-node-f.jsonl"
    p.write_text("".join(json.dumps({"tag": "t", "ts": i, "content": {}}) + "\n"
                         for i in range(n)))
    return p


# ── behavioural: the push path must not touch ledger bytes ───────────────────

def test_a_fully_acknowledged_ledger_is_archived_not_destroyed(monkeypatch, tmp_path):
    """With every peer holding the whole file, rotation is now ALLOWED.

    This test used to assert "byte-identical, no rotation ever" — that was the policy
    while writers were uncoordinated. The shared lock (fleet_queue.ledger_write_lock)
    removed the race, so rotation is enabled again and the property that matters changed:
    the bytes must be PRESERVED in the archive, never merely dropped.
    """
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    before = p.read_bytes()
    stats_before = p.stat()

    # every peer claims the whole file, with a correct whole-file digest
    import hashlib
    digest = hashlib.sha256(before).hexdigest()
    cursors = {peer: {"events-node-f.jsonl:start": 0,
                      "events-node-f.jsonl:end": len(before),
                      "events-node-f.jsonl:digest": digest}
               for peer in ("node-b", "node-a")}

    mod._maybe_truncate_after_ack(p, cursors, "events-node-f.jsonl",
                                  ["node-b", "node-a"], node="node-f")

    import gzip
    segs = sorted(tmp_path.rglob(p.name + ".archive.*.gz"))
    archived = gzip.decompress(segs[0].read_bytes()) if segs else b""
    assert archived == before, "acked bytes were dropped without being preserved"
    assert p.read_bytes() == b"", "the ledger should be empty after a full rotation"


def test_no_rotated_or_archive_files_are_created(monkeypatch, tmp_path):
    """A push must not leave rotation debris behind."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    mod._maybe_truncate_after_ack(p, {}, "events-node-f.jsonl", ["node-b"], node="node-f")
    debris = list(tmp_path.rglob("*.rotated"))
    assert debris == [], f"rotation debris created: {debris}"


def test_the_ledger_path_is_never_absent_or_empty(monkeypatch, tmp_path):
    """Path-based appenders must always find a writable ledger."""
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    mod._maybe_truncate_after_ack(p, {}, "events-node-f.jsonl", ["node-b"], node="node-f")
    assert p.exists() and p.stat().st_size > 0


# ── behavioural: the delta ship sends zero ledger bytes when idle ────────────

def test_an_idle_delta_sends_zero_bytes(monkeypatch, tmp_path):
    """The property that makes truncation unnecessary: nothing new, nothing sent."""
    import hashlib
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    data = p.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    cursors = {"node-b": {"events-node-f.jsonl:start": 0,
                        "events-node-f.jsonl:end": len(data),
                        "events-node-f.jsonl:digest": digest}}
    out = mod._ledger_delta(p, peer="node-b", cursors=cursors,
                            remote_size=len(data), remote_digest=digest,
                            ship_cap=1 << 20)
    content = out[0] if isinstance(out, tuple) else out
    assert content in ("", None, b""), f"idle tick shipped {len(content)} bytes"


def test_a_new_record_is_shipped_and_only_that_record(monkeypatch, tmp_path):
    """Append one line: the delta must carry that line, not the whole file."""
    import hashlib
    mod = _load(monkeypatch, tmp_path)
    p = _ledger(tmp_path)
    data = p.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    cursors = {"node-b": {"events-node-f.jsonl:start": 0,
                        "events-node-f.jsonl:end": len(data),
                        "events-node-f.jsonl:digest": digest}}
    added = json.dumps({"tag": "new", "ts": 99, "content": {}}) + "\n"
    with p.open("a") as fh:
        fh.write(added)
    out = mod._ledger_delta(p, peer="node-b", cursors=cursors,
                            remote_size=len(data), remote_digest=digest,
                            ship_cap=1 << 20)
    content = out[0] if isinstance(out, tuple) else out
    assert "new" in content
    assert len(content) < len(p.read_bytes()), "shipped the whole file instead of the delta"
