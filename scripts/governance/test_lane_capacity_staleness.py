"""Tests for lane_capacity_staleness.check (WS2b)."""
import importlib.util
import json
import os
import pathlib
import sys
import time

_SPEC = importlib.util.spec_from_file_location(
    "lcs", pathlib.Path(__file__).resolve().parent / "lane_capacity_staleness.py")
lcs = importlib.util.module_from_spec(_SPEC)
sys.modules["lcs"] = lcs
_SPEC.loader.exec_module(lcs)


def _write(path, lanes, age_s=0):
    path.write_text(json.dumps({"lanes": lanes}))
    t = time.time() - age_s
    os.utime(path, (t, t))
    return path


def test_fresh_plausible(tmp_path):
    p = _write(tmp_path / "lane_capacity.json",
               {"neuralwatt": {"kind": "subscription", "remaining": 5}})
    age, live_age, issues = lcs.check(p, 72, None)
    assert issues == [] and live_age is None


def test_stale_without_live_overlay(tmp_path):
    p = _write(tmp_path / "lane_capacity.json",
               {"neuralwatt": {"kind": "subscription", "remaining": 5}},
               age_s=100 * 3600)
    _age, _la, issues = lcs.check(p, 72, None)
    assert any("old" in i for i in issues)


def test_fresh_live_overlay_suppresses_static_age(tmp_path):
    p = _write(tmp_path / "lane_capacity.json",
               {"neuralwatt": {"kind": "subscription", "remaining": 5}},
               age_s=100 * 3600)
    live = _write(tmp_path / "lane_capacity_live.json",
                  {"ollama_cloud_2": {"kind": "subscription", "remaining": 500}},
                  age_s=60)
    _age, live_age, issues = lcs.check(p, 72, live)
    assert issues == [] and live_age is not None and live_age < 1


def test_all_included_zero_static(tmp_path):
    p = _write(tmp_path / "lane_capacity.json",
               {"a": {"kind": "subscription", "remaining": 0},
                "b": {"kind": "subscription", "remaining": 0.0}})
    _age, _la, issues = lcs.check(p, 72, None)
    assert any("remaining=0" in i for i in issues)


def test_missing_static_and_no_live(tmp_path):
    _age, _la, issues = lcs.check(None, 72, tmp_path / "nope.json")
    assert issues
