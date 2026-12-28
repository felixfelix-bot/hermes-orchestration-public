"""Tests for lane_capacity_refresh.synth_live."""
import importlib.util
import pathlib
import sys

_SPEC = importlib.util.spec_from_file_location(
    "lcr", pathlib.Path(__file__).resolve().parent / "lane_capacity_refresh.py")
lcr = importlib.util.module_from_spec(_SPEC)
sys.modules["lcr"] = lcr
_SPEC.loader.exec_module(lcr)


def test_refreshes_token_pool_lane():
    static = {"a": {"capacity_unit": "tokens", "window": "weekly"}}
    quota = {"a": {"used_pct": 27.6, "remaining": 138000000, "total": 500000000}}
    out = lcr.synth_live(static, quota, now=100)
    assert out["a"]["included"] == 500000000
    assert out["a"]["used"] == 362000000
    assert out["a"]["remaining"] == 138000000
    assert out["a"]["measured_at"] == 100


def test_skips_non_token_units():
    static = {"nw": {"capacity_unit": "kwh"}, "z": {"capacity_unit": "quota_share"}}
    quota = {"nw": {"remaining": 0, "total": 13.3}, "z": {"remaining": 0, "total": 1}}
    assert lcr.synth_live(static, quota) == {}


def test_skips_missing_or_bad_total():
    static = {"a": {"capacity_unit": "tokens"}}
    assert lcr.synth_live(static, {}) == {}
    assert lcr.synth_live(static, {"a": {"total": None, "remaining": 5}}) == {}
    assert lcr.synth_live(static, {"a": {"total": 0, "remaining": 0}}) == {}


def test_clamps_remaining_over_total():
    static = {"a": {"capacity_unit": "tokens"}}
    out = lcr.synth_live(static, {"a": {"total": 100, "remaining": 150}})
    assert out["a"]["remaining"] == 100 and out["a"]["used"] == 0


def test_probe_dead_clamps_capacity_to_zero():
    # /quota says 500M available, but the probe latched the lane dead (402/403)
    static = {"a": {"capacity_unit": "tokens", "window": "weekly"}}
    quota = {"a": {"total": 500000000, "remaining": 500000000}}
    out = lcr.synth_live(static, quota, probe={"a": {"gen_dead": True}})
    assert out["a"]["remaining"] == 0
    assert out["a"]["used"] == 500000000
    assert out["a"]["_probe_dead"] is True


def test_probe_absent_or_healthy_keeps_quota():
    static = {"a": {"capacity_unit": "tokens"}}
    quota = {"a": {"total": 500, "remaining": 138}}
    assert lcr.synth_live(static, quota, probe=None)["a"]["remaining"] == 138
    assert lcr.synth_live(static, quota, probe={"a": {"gen_dead": False}})["a"]["remaining"] == 138
    assert lcr.synth_live(static, quota, probe={})["a"]["remaining"] == 138


def test_probe_dead_helper():
    assert lcr.probe_dead({"a": {"gen_dead": True}}, "a") is True
    assert lcr.probe_dead({"a": {"gen_dead": False}}, "a") is False
    assert lcr.probe_dead({"a": {}}, "a") is False
    assert lcr.probe_dead(None, "a") is False
    assert lcr.probe_dead({}, "a") is False
