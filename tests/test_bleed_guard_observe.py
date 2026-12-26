"""Tests for the TTL-bounded bleed-guard observe switch."""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "system_bleed_guard", ROOT / "scripts" / "monitors" / "system-bleed-guard.py")
sg = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sg)


def test_observe_marker_expires(tmp_path, monkeypatch):
    marker = tmp_path / ".bleed_guard_observe"
    monkeypatch.setattr(sg, "OBSERVE", marker)
    assert sg._observe_active()[0] is False
    marker.write_text(json.dumps({"reason": "test", "expires_at": time.time() + 60}))
    active, detail = sg._observe_active()
    assert active is True and detail["reason"] == "test"
    marker.write_text(json.dumps({"reason": "test", "expires_at": time.time() - 1}))
    assert sg._observe_active()[0] is False


def test_observe_marker_is_fail_closed(tmp_path, monkeypatch):
    marker = tmp_path / ".bleed_guard_observe"
    monkeypatch.setattr(sg, "OBSERVE", marker)
    marker.write_text("not json")
    assert sg._observe_active()[0] is False
