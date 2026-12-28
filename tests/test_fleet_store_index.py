#!/usr/bin/env python3
"""Unit tests for the cold-storage index/placement/lease (§16.7/§16.9). Run:
  python3 -m pytest tests/test_fleet_store_index.py -q
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "idx", HERE.parent / "scripts" / "fleet" / "fleet_store_index.py")
idx = importlib.util.module_from_spec(spec)
spec.loader.exec_module(idx)


def _frag(root: Path, host: str, records: list[dict]):
    p = root / "nodes" / f"{host}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(json.dumps(r) for r in records) + "\n")


def test_merge_last_wins(tmp_path):
    _frag(tmp_path, "node-a", [{"id": "fs-a", "seq": 1, "state": "pending_move"},
                                 {"id": "fs-a", "seq": 2, "state": "stored"}])
    merged = idx.merge_fragments(tmp_path)
    assert len(merged) == 1 and merged[0]["state"] == "stored"


def test_id_collision_different_origin_path_is_error(tmp_path):
    _frag(tmp_path, "node-a", [{"id": "fs-dup", "seq": 1, "origin_path": "/a"}])
    _frag(tmp_path, "node-b", [{"id": "fs-dup", "seq": 1, "origin_path": "/b"}])
    try:
        idx.merge_fragments(tmp_path)
        assert False, "expected id-collision error"
    except ValueError as exc:
        assert "collision" in str(exc)


def test_same_id_origin_and_dest_merge(tmp_path):
    # origin records pending_move; destination records stored -> ONE entry
    _frag(tmp_path, "node-a", [{"id": "fs-a", "seq": 1, "state": "pending_move",
                                  "origin_path": "/x"}])
    _frag(tmp_path, "node-b", [{"id": "fs-a", "seq": 2, "state": "stored",
                              "origin_path": "/x"}])
    merged = idx.merge_fragments(tmp_path)
    assert len(merged) == 1 and merged[0]["state"] == "stored"


def test_placement_floor(tmp_path):
    import os
    # floor disabled: a tiny need fits
    ok, why = idx.placement_ok(tmp_path, 1, floor_bytes=0, floor_pct=0.0)
    assert ok, why
    # request more than free -> refused even with no extra floor
    st = os.statvfs(str(tmp_path))
    too_big = st.f_bavail * st.f_frsize + 1
    ok2, why2 = idx.placement_ok(tmp_path, too_big, floor_bytes=0, floor_pct=0.0)
    assert not ok2 and "floor" in why2


def test_lease_acquire_release(tmp_path):
    lp = tmp_path / "lease.json"
    ok, _ = idx.acquire_lease(lp, "node-a", ttl=100, now=1000.0)
    assert ok
    ok2, why = idx.acquire_lease(lp, "node-b", ttl=100, now=1001.0)
    assert not ok2 and "held by node-a" in why
    # stale -> takeover
    ok3, _ = idx.acquire_lease(lp, "node-b", ttl=100, now=1200.0)
    assert ok3
    assert idx.release_lease(lp, "node-b") and not lp.exists()


def test_docker_guard():
    assert idx.docker_image_safe(["sha256:abc"], saved_tar_exists=False)
    assert not idx.docker_image_safe([], saved_tar_exists=False)
    assert idx.docker_image_safe([], saved_tar_exists=True)


def test_redaction_drops_paths(tmp_path):
    e = {"id": "fs-a", "class": "cold", "origin_host": "node-a",
         "origin_path": "/home/fleet/secret-ish/path", "dest_host": "node-b",
         "dest_path": "/store/fs-a", "size": 10, "manifest_sha256": "abc"}
    r = idx.redact_entry(e)
    assert "origin_path" not in r and "dest_path" not in r
    assert r["id"] == "fs-a" and r["manifest_sha256"] == "abc"


def test_mapping_recoverable_without_local_map(tmp_path):
    entries = [{"id": "fs-a", "origin_host": "node-a",
                "origin_path": "/x/real", "dest_host": "node-b", "dest_path": "/store/fs-a"}]
    # 'channel' = the privately replicated mapping shipped to another node
    channel = idx.write_mapping(idx.path_mapping(entries), tmp_path / "peer" / "map.json")
    got = idx.resolve_entry("fs-a", [channel])
    assert got and got["origin_path"] == "/x/real"
    assert idx.resolve_entry("nope", [channel]) is None


def test_move_legal_and_gc(tmp_path):
    assert idx.move_legal({"regenerable": True}, ssd_present=False)
    assert not idx.move_legal({"regenerable": False}, ssd_present=False)
    assert idx.move_legal({"regenerable": False}, ssd_present=True)
    # GC needs a recent re-verified copy on a DIFFERENT host
    entry = {"origin_host": "node-a"}
    now = 1_000_000.0
    assert not idx.gc_allowed(entry, [{"host": "node-a", "verified_at": now}], now)
    assert idx.gc_allowed(entry, [{"host": "node-b", "verified_at": now - 10}], now)
    assert not idx.gc_allowed(entry, [{"host": "node-b", "verified_at": now - 99999}], now)


def test_get_refuses_without_pinned_fingerprint(tmp_path):
    res = idx.get_entry({"id": "fs-a", "dest_host": "node-b", "dest_path": "/x"},
                        tmp_path, fingerprints={})
    assert res["ok"] is False and res.get("offline") and "pinned" in res["reason"]


if __name__ == "__main__":
    import sys
    import tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                with tempfile.TemporaryDirectory() as d:
                    fn(Path(d))
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
