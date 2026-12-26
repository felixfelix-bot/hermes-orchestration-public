#!/usr/bin/env python3
"""D-140+: all-exhausted re-admits probe-healthy latched keys.

Run: /usr/bin/python3 -m pytest tests/test_latch_readmit.py -q
"""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

spec = importlib.util.spec_from_file_location("zp", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(spec)
sys.modules["zp"] = zp
spec.loader.exec_module(zp)


def _probe(tmp_path, names):
    p = tmp_path / "probe.json"
    now = time.time()
    p.write_text(json.dumps({n: {"ts": now, "ok": True} for n in names}))
    return p


def test_readmits_probe_healthy_key(tmp_path, monkeypatch):
    monkeypatch.setattr(zp, "_PROBE_HEALTH_PATH", str(_probe(tmp_path, ["ollama_cloud"])))
    monkeypatch.setattr(zp, "_LAST_KEY_READMIT", 0.0)
    monkeypatch.setattr(zp, "_is_manually_disabled", lambda n: False)
    monkeypatch.setattr(zp, "_ollama_paywall_active", lambda n: False)
    monkeypatch.setattr(zp, "_zai_key_health", {
        "ollama_cloud": {"healthy": False, "retry_after": time.time() + 3600,
                         "consecutive_failures": 5},
    })
    monkeypatch.setattr(zp, "_delivery_events", {})
    assert zp._reset_all_latches("test") is True
    assert zp._zai_key_health["ollama_cloud"]["healthy"] is True
    assert zp._zai_key_health["ollama_cloud"]["retry_after"] == 0


def test_does_not_readmit_nonprobe_healthy(tmp_path, monkeypatch):
    monkeypatch.setattr(zp, "_PROBE_HEALTH_PATH", str(_probe(tmp_path, ["ollama_cloud"])))
    monkeypatch.setattr(zp, "_LAST_KEY_READMIT", 0.0)
    monkeypatch.setattr(zp, "_is_manually_disabled", lambda n: False)
    monkeypatch.setattr(zp, "_ollama_paywall_active", lambda n: False)
    monkeypatch.setattr(zp, "_zai_key_health", {
        "some_lane": {"healthy": False, "retry_after": time.time() + 3600,
                      "consecutive_failures": 5},
    })
    monkeypatch.setattr(zp, "_delivery_events", {})
    zp._reset_all_latches("test")
    assert zp._zai_key_health["some_lane"]["healthy"] is False


def test_preserves_manual_disable(tmp_path, monkeypatch):
    monkeypatch.setattr(zp, "_PROBE_HEALTH_PATH", str(_probe(tmp_path, ["ollama_cloud"])))
    monkeypatch.setattr(zp, "_LAST_KEY_READMIT", 0.0)
    monkeypatch.setattr(zp, "_is_manually_disabled", lambda n: True)  # operator flag
    monkeypatch.setattr(zp, "_ollama_paywall_active", lambda n: False)
    monkeypatch.setattr(zp, "_zai_key_health", {
        "ollama_cloud": {"healthy": False, "retry_after": time.time() + 3600},
    })
    monkeypatch.setattr(zp, "_delivery_events", {})
    zp._reset_all_latches("test")
    assert zp._zai_key_health["ollama_cloud"]["healthy"] is False


def test_rate_limited(monkeypatch):
    monkeypatch.setattr(zp, "_LAST_KEY_READMIT", time.time())  # just reset
    monkeypatch.setattr(zp, "_zai_key_health", {
        "x": {"healthy": False, "retry_after": time.time() + 9},
    })
    monkeypatch.setattr(zp, "_delivery_events", {})
    zp._reset_all_latches("test")
    assert zp._zai_key_health["x"]["healthy"] is False  # within 30s window
