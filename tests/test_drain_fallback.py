#!/usr/bin/env python3
"""drain_fallback: bounded Codex fallback for spatial/review requests."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine" / "src"
spec = importlib.util.spec_from_file_location("drain_fallback", HERE / "drain_fallback.py")
df = importlib.util.module_from_spec(spec)
spec.loader.exec_module(df)


class H(dict):
    pass


def test_load_config_defaults_and_override(tmp_path):
    assert df.load_config(None)["enabled"] is False
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"enabled": True, "max_per_hour": 5, "bogus": 1}))
    cfg = df.load_config(p)
    assert cfg["enabled"] is True and cfg["max_per_hour"] == 5
    assert "bogus" not in cfg                      # unknown keys dropped
    assert df.load_config(tmp_path / "missing.json")["enabled"] is False


def test_signaled_sources():
    assert df.signaled({}, "plot") is True
    assert df.signaled({}, "spatial") is True
    assert df.signaled({}, "coding-worker") is False
    assert df.signaled(H({"X-Require-Spatial": "true"}), "") is True
    assert df.signaled(H({"X-Task-Class": "schematic_review"}), "") is True
    assert df.signaled(H({"X-Task-Class": "code-review"}), "") is False
    assert df.signaled({}, "") is False


def test_hourly_budget_caps_and_resets():
    b = df.HourlyBudget(2)
    assert b.allow(1000.0) and b.allow(1001.0)
    assert not b.allow(1002.0)                      # capped
    assert b.allow(1000.0 + 3601.0)                 # new window
    assert df.HourlyBudget(0).allow(0.0) is False   # 0 = disabled


def test_allowed_matrix():
    cfg = {"enabled": True, "require_stream": True,
           "exclude_caller_classes": ["sold"]}
    assert df.allowed(cfg, "internal", kill_switch_present=False,
                      budget_allows=True, has_stream=True) == (True, "ok")
    assert df.allowed({**cfg, "enabled": False}, "internal", kill_switch_present=False,
                      budget_allows=True, has_stream=True)[1] == "disabled"
    assert df.allowed(cfg, "internal", kill_switch_present=True,
                      budget_allows=True, has_stream=True)[1] == "kill_switch"
    assert df.allowed(cfg, "sold", kill_switch_present=False,
                      budget_allows=True, has_stream=True)[1] == "caller_excluded"
    assert df.allowed(cfg, "internal", kill_switch_present=False,
                      budget_allows=True, has_stream=False)[1] == "stream_required"
    assert df.allowed(cfg, "internal", kill_switch_present=False,
                      budget_allows=False, has_stream=True)[1] == "budget"
