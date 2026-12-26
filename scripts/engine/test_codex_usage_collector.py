#!/usr/bin/env python3
"""Codex usage collector (t_63eda1f3 / T4): pure parser + quota entry.

Pins the ``/backend-api/wham/usage`` shape observed live 2026-10-06 so a schema
change fails loudly instead of silently mis-pricing the lane.
"""
import importlib.util as _ilu
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
_spec = _ilu.spec_from_file_location("src.balance_collectors",
                                     HERE / "src" / "balance_collectors.py")
_mod = _ilu.module_from_spec(_spec)
sys.modules["src.balance_collectors"] = _mod
_spec.loader.exec_module(_mod)

from src.balance_collectors import codex_quota_entry, parse_codex_usage  # noqa: E402

LIVE_FREE = {
    "plan_type": "free",
    "rate_limit": {
        "allowed": True,
        "limit_reached": False,
        "primary_window": {"used_percent": 0, "limit_window_seconds": 2592000,
                           "reset_after_seconds": 2592001, "reset_at": 1793881808},
        "secondary_window": None,
    },
    "credits": {"has_credits": False, "balance": None},
}


def test_parses_the_live_free_shape():
    u = parse_codex_usage(LIVE_FREE)
    assert u is not None
    assert u.used_pct == 0.0
    assert u.plan_type == "free"
    assert u.limit_window_seconds == 2592000
    assert u.reset_at == 1793881808
    assert u.allowed is True
    assert u.limit_reached is False


def test_used_percent_drives_the_entry():
    u = parse_codex_usage({"rate_limit": {"primary_window": {"used_percent": 87.5}}})
    entry = codex_quota_entry(u)
    assert entry["used_pct"] == 87.5
    assert entry["remaining_pct"] == 12.5
    assert entry["is_exhausted"] is False


def test_clamps_out_of_range_percentages():
    assert parse_codex_usage({"rate_limit": {"primary_window": {"used_percent": 140}}}).used_pct == 100.0
    assert parse_codex_usage({"rate_limit": {"primary_window": {"used_percent": -5}}}).used_pct == 0.0


def test_limit_reached_marks_exhausted():
    u = parse_codex_usage({"rate_limit": {"limit_reached": True,
                                          "primary_window": {"used_percent": 10}}})
    assert codex_quota_entry(u)["is_exhausted"] is True


def test_missing_window_is_zero_not_depleted():
    u = parse_codex_usage({"plan_type": "pro"})
    assert u is not None and u.used_pct == 0.0 and u.plan_type == "pro"


def test_bad_shape_is_none_and_entry_is_empty():
    assert parse_codex_usage(None) is None
    assert parse_codex_usage("nope") is None
    assert codex_quota_entry(None) == {}
