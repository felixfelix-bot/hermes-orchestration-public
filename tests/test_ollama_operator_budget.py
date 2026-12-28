#!/usr/bin/env python3
"""TDD contract: explicit per-lane Ollama operator budgets."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "scripts" / "engine"
SRC = ENGINE / "src"
sys.path.insert(0, str(SRC))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


lanes = _load("ollama_lanes_operator_budget_test", SRC / "ollama_lanes.py")
tracker = _load("ollama_quota_tracker_operator_budget_test", SRC / "ollama_quota_tracker.py")


def _db(tmp_path: Path, rows: list[tuple[str, float, int]]) -> Path:
    db = tmp_path / "usage.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE api_calls (key_name TEXT, ts REAL, total_tokens INTEGER)")
    con.executemany("INSERT INTO api_calls VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    return db


def _registry(tmp_path: Path, budget: object) -> Path:
    p = tmp_path / "lanes.yaml"
    p.write_text(yaml.safe_dump({"lanes": {"ollama_cloud": {
        "account_alias": "one", "key_env": "ONE", "plan": "weekly_pool",
        "monthly_budget": False, "quota_windows": ["session", "weekly"],
        "operator_budget": budget,
    }}}))
    return p


def test_enabled_budget_is_per_lane_and_capped_at_boundary(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    db = _db(tmp_path, [("ollama_cloud", now - 60, 100),
                        ("ollama_cloud_2", now - 60, 1000)])
    registry = _registry(tmp_path, {"enabled": True, "window": "weekly", "tokens": 100})
    monkeypatch.setenv("HERMES_OLLAMA_LANES", str(registry))
    status = tracker.get_quota_status(str(db), now=now, key_name="ollama_cloud")
    other = tracker.get_quota_status(str(db), now=now, key_name="ollama_cloud_2")
    assert status["operator_budget"]["window"] == "weekly"
    assert status["operator_budget"]["tokens"] == 100
    assert status["operator_budget_used_tokens"] == 100
    assert status["operator_budget_used_pct"] == 100.0
    assert status["operator_capped"] is True
    assert status["regime"] == "operator_capped"
    assert other["operator_capped"] is False


def test_budget_is_not_a_cap_before_boundary(tmp_path, monkeypatch):
    now = 2_000_000_000.0
    db = _db(tmp_path, [("ollama_cloud", now - 60, 99)])
    monkeypatch.setenv("HERMES_OLLAMA_LANES", str(_registry(
        tmp_path, {"enabled": True, "window": "weekly", "tokens": 100})))
    status = tracker.get_quota_status(str(db), now=now)
    assert status["operator_capped"] is False
    assert status["operator_budget_used_pct"] == 99.0


@pytest.mark.parametrize("budget", [
    {"enabled": True, "window": "weekly"},
    {"enabled": True, "window": "nonsense", "tokens": 10},
    {"enabled": True, "window": "weekly", "tokens": 0},
])
def test_malformed_enabled_budget_fails_closed(tmp_path, monkeypatch, budget):
    monkeypatch.setenv("HERMES_OLLAMA_LANES", str(_registry(tmp_path, budget)))
    parsed = lanes.operator_budget("ollama_cloud")
    assert parsed["enabled"] is True
    assert parsed["valid"] is False
    assert parsed["capped"] is True


def test_absent_or_disabled_budget_preserves_normal_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_OLLAMA_LANES", str(_registry(tmp_path, {"enabled": False})))
    parsed = lanes.operator_budget("ollama_cloud")
    assert parsed == {"enabled": False, "valid": True, "capped": False}


@pytest.mark.parametrize("contents", [
    "lanes: [", "- not-a-mapping", "[]", "null", "lanes: null", "lanes: []",
    "lanes:\n  ollama_cloud: broken",
])
def test_unreadable_or_malformed_registry_fails_operator_budget_closed(tmp_path, monkeypatch, contents):
    """A broken policy file must not turn a previously configured cap into an
    unlimited lane. Policy availability is a fail-closed routing prerequisite."""
    registry = tmp_path / "broken-lanes.yaml"
    registry.write_text(contents)
    monkeypatch.setenv("HERMES_OLLAMA_LANES", str(registry))
    parsed = lanes.operator_budget("ollama_cloud")
    assert parsed["enabled"] is True
    assert parsed["valid"] is False
    assert parsed["capped"] is True
    status = tracker.get_quota_status(str(_db(tmp_path, [])), now=2_000_000_000.0)
    assert status["regime"] == "operator_capped"
    assert status["operator_capped"] is True


@pytest.mark.parametrize("tokens", [0.5, float("inf"), float("nan")])
def test_noninteger_or_nonfinite_enabled_budget_fails_closed(tmp_path, monkeypatch, tokens):
    monkeypatch.setenv("HERMES_OLLAMA_LANES", str(_registry(
        tmp_path, {"enabled": True, "window": "weekly", "tokens": tokens})))
    parsed = lanes.operator_budget("ollama_cloud")
    assert parsed["enabled"] is True
    assert parsed["valid"] is False
    assert parsed["capped"] is True
    status = tracker.get_quota_status(str(_db(tmp_path, [])), now=2_000_000_000.0)
    assert status["regime"] == "operator_capped"
    assert status["operator_capped"] is True


def test_explicit_null_operator_budget_fails_closed(tmp_path, monkeypatch):
    registry = tmp_path / "null-budget.yaml"
    registry.write_text("lanes:\n  ollama_cloud:\n    operator_budget: null\n")
    monkeypatch.setenv("HERMES_OLLAMA_LANES", str(registry))
    parsed = lanes.operator_budget("ollama_cloud")
    assert parsed["enabled"] is True
    assert parsed["valid"] is False
    assert parsed["capped"] is True
