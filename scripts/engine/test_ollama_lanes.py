#!/usr/bin/env python3
"""Lane identity/fingerprint/plan registry tests (no secret output)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "ollama_lanes_under_test", ROOT / "scripts" / "engine" / "src" / "ollama_lanes.py")
ol = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ol
SPEC.loader.exec_module(ol)

ENV = {
    "OLLAMA_CLOUD_API_KEY": "key-one-secret",
    "OLLAMA_CLOUD_API_KEY_2": "key-two-secret",
    "OLLAMA_CLOUD_API_KEY_4_SLEEPY_EASLEY_477": "key-four-secret",
}


def test_real_registry_lanes_distinct():
    data = ol.load_registry(ROOT / "state/fleet/ollama_lanes.yaml")
    assert set(data["lanes"]) == {"ollama_cloud", "ollama_cloud_2", "ollama_cloud_4"}
    assert "ollama_cloud_3" in (data.get("retired_lanes") or {})
    errors = ol.audit_lanes(ENV, data)
    assert errors == []


def test_retired_lane_key_is_ignored_not_flagged():
    data = ol.load_registry(ROOT / "state/fleet/ollama_lanes.yaml")
    env = dict(ENV)
    env["OLLAMA_CLOUD_API_KEY_3_STOIC_HERSCHEL_499"] = "retired-key-secret"
    assert ol.audit_lanes(env, data) == []
    # An unknown non-retired key still fails closed.
    env["OLLAMA_CLOUD_API_KEY_9"] = "new-key"
    errs = ol.audit_lanes(env, data)
    assert any("no lane registry entry" in e for e in errs), errs


def test_fingerprints_unique_and_never_raw():
    fp1 = ol.key_fingerprint(ENV["OLLAMA_CLOUD_API_KEY"])
    fp2 = ol.key_fingerprint(ENV["OLLAMA_CLOUD_API_KEY_2"])
    assert len(fp1) == 12 and fp1 != fp2
    assert "secret" not in fp1
    assert ol.key_fingerprint("") == ""


def test_duplicate_key_fingerprint_rejected():
    data = ol.load_registry(ROOT / "state/fleet/ollama_lanes.yaml")
    env = dict(ENV)
    env["OLLAMA_CLOUD_API_KEY_2"] = env["OLLAMA_CLOUD_API_KEY"]
    errors = ol.audit_lanes(env, data)
    assert any("duplicates lane" in e for e in errors), errors


def test_missing_key_and_unregistered_env_rejected():
    data = ol.load_registry(ROOT / "state/fleet/ollama_lanes.yaml")
    env = dict(ENV)
    env.pop("OLLAMA_CLOUD_API_KEY")
    env["OLLAMA_CLOUD_API_KEY_9"] = "new-key"
    errors = ol.audit_lanes(env, data)
    assert any("missing/empty" in e for e in errors)
    assert any("no lane registry entry" in e for e in errors)


def test_weekly_only_lane_ignores_monthly_window():
    windows = {"session": {"usage": 0.1}, "weekly": {"usage": 0.2},
               "monthly": {"usage": 1.93}}
    out = ol.filter_server_windows("ollama_cloud_4", windows,
                                   ROOT / "state/fleet/ollama_lanes.yaml")
    assert "monthly" not in out and set(out) == {"session", "weekly"}
    monthly = ol.filter_server_windows("ollama_cloud", windows,
                                       ROOT / "state/fleet/ollama_lanes.yaml")
    assert "monthly" in monthly


def test_lane_status_fields_have_alias_plan_fp():
    st = ol.lane_status_fields("ollama_cloud_4", "key-four-secret",
                               ROOT / "state/fleet/ollama_lanes.yaml")
    assert st["account_alias"] == "sleepy_easley_477"
    assert st["plan"] == "weekly_pool"
    assert st["monthly_budget"] is False
    assert st["key_fp"] == ol.key_fingerprint("key-four-secret")
