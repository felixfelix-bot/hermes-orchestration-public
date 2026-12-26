#!/usr/bin/env python3
"""Unit tests for the review-findings drainer (pure helpers)."""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load():
    spec = importlib.util.spec_from_file_location("rfa", HERE / "review_findings_apply.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rfa = _load()


def test_find_manifests_missing_dir(tmp_path):
    assert rfa.find_manifests(tmp_path / "nope") == []


def test_find_manifests_sorted_by_mtime(tmp_path):
    (tmp_path / "b.json").write_text("{}")
    time.sleep(0.01)
    (tmp_path / "a.json").write_text("{}")
    (tmp_path / "ignore.txt").write_text("x")
    names = [p.name for p in rfa.find_manifests(tmp_path)]
    assert names == ["b.json", "a.json"]


def test_emitter_found_next_to_script():
    assert rfa._emitter(Path("/nonexistent")) is not None  # review_fix_emit.py sits beside it


if __name__ == "__main__":
    import tempfile, traceback
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(Path(tempfile.mkdtemp())); print(f"ok   {name}")
            except Exception:  # noqa: BLE001
                fails += 1; print(f"FAIL {name}"); traceback.print_exc()
    raise SystemExit(1 if fails else 0)
