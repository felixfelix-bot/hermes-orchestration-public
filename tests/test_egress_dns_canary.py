#!/usr/bin/env python3
"""Tests for egress_dns_canary.py (read-only egress DNS health)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
spec = importlib.util.spec_from_file_location("edc", HERE / "egress_dns_canary.py")
edc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(edc)


def test_healthy_when_pin_is_repair_only_noop():
    verdict = edc.evaluate(
        {"needs_apply": True, "reason": "already resolving"},
        timer_active=True,
        service_result="success",
        probe_ok=True,
    )
    assert verdict == {"ok": True, "reasons": []}


def test_healthy_when_pin_is_already_applied():
    verdict = edc.evaluate(
        {"needs_apply": False, "reason": ""},
        timer_active=True,
        service_result="success",
        probe_ok=True,
    )
    assert verdict["ok"]


def test_timer_inactive_fails():
    verdict = edc.evaluate({}, timer_active=False, service_result="success", probe_ok=True)
    assert not verdict["ok"]
    assert "timer_inactive" in verdict["reasons"]


def test_failed_service_fails():
    verdict = edc.evaluate({}, timer_active=True, service_result="failed", probe_ok=True)
    assert not verdict["ok"]
    assert "pin_service_failed" in verdict["reasons"]


def test_probe_unresolved_fails():
    verdict = edc.evaluate({}, timer_active=True, service_result="success", probe_ok=False)
    assert not verdict["ok"]
    assert "probe_unresolved" in verdict["reasons"]


def test_unapplied_repair_fails():
    verdict = edc.evaluate(
        {"needs_apply": True, "reason": "", "current_dns": []},
        timer_active=True,
        service_result="success",
        probe_ok=True,
    )
    assert not verdict["ok"]
    assert "pin_not_applied" in verdict["reasons"]


def test_pin_error_fails():
    verdict = edc.evaluate(
        {"error": "resolvectl: permission denied"},
        timer_active=True,
        service_result="success",
        probe_ok=True,
    )
    assert not verdict["ok"]
    assert "pin_error" in verdict["reasons"]


def test_changed_with_failed_probe_fails():
    verdict = edc.evaluate(
        {"changed": True, "probe_ok": False},
        timer_active=True,
        service_result="success",
        probe_ok=False,
    )
    assert not verdict["ok"]
    assert "pin_probe_failed" in verdict["reasons"]


def test_parse_pin_tolerates_garbage():
    assert edc.parse_pin("not json") == {}
    assert edc.parse_pin("") == {}
    assert edc.parse_pin('{"needs_apply": false}') == {"needs_apply": False}
