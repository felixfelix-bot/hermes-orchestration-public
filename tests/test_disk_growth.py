"""Tests for the bounded disk-growth sampler (2026-11-28)."""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "disk_growth_under_test", ROOT / "scripts" / "fleet" / "disk_growth.py"
)
dg = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(dg)


def test_parse_du_kb():
    assert dg.parse_du_kb("1024\t/home/x\n2048\t/home/y\n") == {
        "/home/x": 1024 * 1024,
        "/home/y": 2048 * 1024,
    }


def test_compute_alerts_uses_previous_sample():
    prev = {"dirs": {"/home/a": 10, "/home/b": 10}}
    curr = {"dirs": {"/home/a": 10 + 2_000_000_000, "/home/b": 11}}
    alerts = dg.compute_alerts(prev, curr, threshold_bytes=1_000_000_000)
    assert alerts == [("/home/a", 2_000_000_000)]


def test_compute_alerts_first_sample_is_quiet():
    assert dg.compute_alerts(None, {"dirs": {"/home/a": 10}}, 1) == []


def test_rotate_keeps_recent(tmp_path):
    path = tmp_path / "growth.jsonl"
    now = time.time()
    rows = [
        {"ts": now - 40 * 86400, "root": "/home", "dirs": {"/home": 1}},
        {"ts": now - 1 * 86400, "root": "/home", "dirs": {"/home": 2}},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    assert dg.rotate(path, keep_days=30, now=now) == 1
    kept = dg.load_samples(path)
    assert len(kept) == 1
    assert kept[0]["ts"] == rows[1]["ts"]


def test_once_writes_and_alerts(tmp_path, capsys):
    root = tmp_path / "root"
    sub = root / "sub"
    sub.mkdir(parents=True)
    (sub / "blob").write_bytes(b"x" * 1024)
    out = tmp_path / "growth.jsonl"
    common = ["--once", "--root", str(root), "--out", str(out),
              "--threshold-gb", "0.000001", "--keep-days", "30"]
    assert dg.main(common) == 0
    first = dg.load_samples(out)
    assert len(first) == 1
    assert any(p.startswith(str(root)) for p in first[0]["dirs"])
    (sub / "blob").write_bytes(b"x" * 3_000_000)
    assert dg.main(common) == 0
    captured = capsys.readouterr().out
    assert "GROWTH-ALERT" in captured
    assert len(dg.load_samples(out)) == 2
