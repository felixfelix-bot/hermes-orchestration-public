#!/usr/bin/env python3
"""Unit tests for the cold-storage verifier (§16 Phase 1). Run:
  python3 -m pytest tests/test_fleet_store_verify.py -q
"""
from __future__ import annotations

import importlib.util
import os
import shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "v", HERE.parent / "scripts" / "fleet" / "fleet_store_verify.py")
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)


def _tree(root: Path):
    (root / "sub").mkdir(parents=True)
    (root / "a.txt").write_text("hello")
    (root / "sub" / "b.bin").write_bytes(b"\x00" * 4096)


def test_enumerate_and_digest(tmp_path):
    src = tmp_path / "src"
    _tree(src)
    entries, problems = v.enumerate_manifest(src)
    assert problems == []
    rels = {e["relpath"] for e in entries}
    assert {"a.txt", "sub", "sub/b.bin"} <= rels
    f = next(e for e in entries if e["relpath"] == "a.txt")
    assert f["type"] == "file" and len(f["sha256"]) == 64
    assert v.manifest_digest(entries) == v.manifest_digest(list(entries))


def test_unreadable_is_recorded_and_refused(tmp_path):
    src = tmp_path / "src"
    _tree(src)
    secret = src / "locked"
    secret.write_text("x")
    os.chmod(secret, 0)  # unreadable to the (non-root) owner
    entries, problems = v.enumerate_manifest(src)
    if problems:  # running as root would read it anyway
        assert any(p["status"] == "unreadable" for p in problems)
        res = v.verify(src, tmp_path / "dst", apply=False)
        assert res["verified"] is False and "refused" in res


def test_verify_ok_after_identical_copy(tmp_path):
    src = tmp_path / "src"
    _tree(src)
    dst = tmp_path / "dst"
    shutil.copytree(src, dst / src.name)
    res = v.verify(src, dst, apply=False)
    assert res["verified"] is True and res["state"] == "stored"
    assert res["verify_method"]["method"] == "manifest_sha256"


def test_verify_mismatch_refused(tmp_path):
    src = tmp_path / "src"
    _tree(src)
    dst = tmp_path / "dst"
    shutil.copytree(src, dst / src.name)
    (dst / src.name / "a.txt").write_text("tampered")
    res = v.verify(src, dst, apply=False)
    assert res["verified"] is False and res["refused"] == "manifest mismatch"


def test_denylisted_source_refused(tmp_path):
    src = tmp_path / "src"
    _tree(src)
    (src / "auth.json").write_text('{"token":"x"}')
    res = v.verify(src, tmp_path / "dst", apply=False)
    assert res["verified"] is False and "denylisted" in res["refused"]


def test_put_two_phase_move_refused_for_irreplaceable(tmp_path):
    src = tmp_path / "src"
    _tree(src)
    store, index = tmp_path / "store", tmp_path / "index"
    res = v.put(src, store, index, "node-a", 1, move=True, regenerable=False)
    assert res["verified"] and res["entry_id"].startswith("fs-node-a-")
    assert src.exists() and res.get("move_refused")
    import json
    origin = (index / "nodes" / "node-a.jsonl").read_text().splitlines()
    assert json.loads(origin[0])["state"] == "pending_move"
    dest = (index / "nodes" / f"{os.uname().nodename}.jsonl").read_text().splitlines()
    assert any(json.loads(l)["state"] == "stored" for l in dest)


def test_put_move_regenerable_deletes_origin(tmp_path):
    src = tmp_path / "src"
    _tree(src)
    res = v.put(src, tmp_path / "store", tmp_path / "index", "node-a", 2,
                move=True, regenerable=True)
    assert res["verified"] and res["moved"] and not src.exists()


def test_put_refused_keeps_origin(tmp_path):
    src = tmp_path / "src"
    _tree(src)
    (src / "auth.json").write_text("x")
    res = v.put(src, tmp_path / "store", tmp_path / "index", "node-a", 3)
    assert not res["verified"] and src.exists()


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
