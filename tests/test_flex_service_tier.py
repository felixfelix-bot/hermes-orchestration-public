#!/usr/bin/env python3
"""Flex service-tier policy (2026-10-12).

Only the ASYNC class on a flex-capable lane opts into the provider's cheaper
best-effort `service_tier:"flex"`. Interactive/sold/priority stay standard.
The kill switch disables it entirely.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "engine"))
sys.path.insert(0, str(ROOT / "scripts" / "engine" / "src"))

zai = pytest.importorskip("zai_proxy")

POL = {
    "enabled": True,
    "flex_lanes": ["deepinfra"],
    "classes": {"async": "flex", "internal": "standard", "sold": "standard",
                "priority": "priority", "aux": "standard"},
}


@pytest.fixture
def pol(monkeypatch):
    monkeypatch.setattr(zai, "_flex_enabled", lambda: True)
    monkeypatch.setattr(zai, "_flex_policy", lambda: POL)


def test_async_on_flex_lane_sets_flex(pol):
    b = {}
    assert zai._apply_flex(b, "deepinfra", "async") is True
    assert b["service_tier"] == "flex"


def test_non_async_classes_stay_standard(pol):
    for c in ("internal", "sold", "priority", "aux", "interactive"):
        b = {}
        assert zai._apply_flex(b, "deepinfra", c) is False, c
        assert "service_tier" not in b, c


def test_non_flex_lane_stays_standard(pol):
    b = {}
    assert zai._apply_flex(b, "openrouter", "async") is False
    assert "service_tier" not in b


def test_kill_switch_disables_flex(monkeypatch):
    monkeypatch.setattr(zai, "_flex_enabled", lambda: False)
    b = {}
    assert zai._apply_flex(b, "deepinfra", "async") is False
    assert "service_tier" not in b


def test_caller_class_resolves_async():
    assert zai._resolve_caller_class({"X-Priority": "async"}) == "async"
    assert zai._resolve_caller_class({"X-Priority": " Async "}) == "async"
    assert zai._resolve_caller_class({"X-Priority": "sold"}) == "sold"
    assert zai._resolve_caller_class({"X-Task-Type": "compression"}) == "aux"
    assert zai._resolve_caller_class({}) == "internal"
