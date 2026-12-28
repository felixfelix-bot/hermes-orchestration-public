"""Tunnel-aware egress check (role 42): observed egress must be the OMR server."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


eh = _load("egress_health_mod", "scripts/fleet/egress_health.py")


def test_no_expectation_always_matches():
    assert eh.tunnel_matches(None, "") is True
    assert eh.tunnel_matches("1.2.3.4", "") is True


def test_matching_egress_passes():
    assert eh.tunnel_matches("167.235.218.44", "167.235.218.44") is True
    assert eh.tunnel_matches(" 167.235.218.44\n", "167.235.218.44") is True


def test_bypassed_or_missing_egress_fails():
    assert eh.tunnel_matches("80.187.84.105", "167.235.218.44") is False
    assert eh.tunnel_matches(None, "167.235.218.44") is False


def test_probe_marks_path_unhealthy_when_tunnel_bypassed(monkeypatch):
    monkeypatch.setattr(eh, "_ping", lambda *a, **k: True)
    monkeypatch.setattr(eh, "_tls_ms", lambda *a, **k: 42.0)
    monkeypatch.setattr(eh, "_egress_ip", lambda *a, **k: "80.187.84.105")
    res = eh.probe_interface("enp0s31f6", "192.0.2.50.1",
                             ["api.deepseek.com"], 8, 2, "167.235.218.44")
    assert res["egress_ip"] == "80.187.84.105"
    assert res["tunnel_ok"] is False
    assert res["ok_providers"] == 0
    assert eh.score(res) == -1.0


def test_probe_passes_when_tunnel_matches(monkeypatch):
    monkeypatch.setattr(eh, "_ping", lambda *a, **k: True)
    monkeypatch.setattr(eh, "_tls_ms", lambda *a, **k: 42.0)
    monkeypatch.setattr(eh, "_egress_ip", lambda *a, **k: "167.235.218.44")
    res = eh.probe_interface("enp0s31f6", "192.0.2.50.1",
                             ["api.deepseek.com"], 8, 2, "167.235.218.44")
    assert res["tunnel_ok"] is True
    assert res["ok_providers"] == 1
    assert eh.score(res) > 0
