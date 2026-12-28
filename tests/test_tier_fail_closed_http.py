#!/usr/bin/env python3
"""A tier whose qualified pool is empty must return 503 without dispatching."""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "scripts" / "engine"


def _load():
    sys.path.insert(0, str(ENGINE))
    spec = importlib.util.spec_from_file_location("zp_tier_503_test", ENGINE / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class _Handler:
    def __init__(self):
        self.status = None
        self.headers = {}
        self.body = bytearray()
        self._response_started = False

    def send_response(self, code): self.status = code
    def send_header(self, key, value): self.headers[key] = value
    def end_headers(self): pass
    def _pressure_enforce(self, *args): return False

    class _Writer:
        def __init__(self, owner): self.owner = owner
        def write(self, data): self.owner.body.extend(data)
    @property
    def wfile(self): return self._Writer(self)


def test_empty_fail_closed_tier_pool_returns_503_without_dial(monkeypatch, tmp_path):
    zp = _load()
    h = _Handler()
    request = b'{"model":"tier/fleet-3","messages":[{"role":"user","content":"x"}]}'
    h.headers = {"Content-Length": str(len(request))}
    h.rfile = io.BytesIO(request)
    h.client_address = ("127.0.0.1", 12345)
    h._session_id = None
    h._caller_class = "internal"
    h._review_requested = False
    monkeypatch.setattr(zp.os.path, "exists", lambda path: False)
    monkeypatch.setattr(zp, "_tier_alias_resolve", lambda model, sid: (model, "empty_pool_fail_closed"))
    monkeypatch.setattr(zp, "_pressure_shadow", lambda *args: None)
    monkeypatch.setattr(zp, "_auto_tier_profile", lambda model: None)
    monkeypatch.setattr(zp, "_tier_resolution_shadow", lambda *args: None)
    monkeypatch.setattr(zp, "_is_review_request", lambda *args: False)
    monkeypatch.setattr(zp, "_resolve_task_type", lambda *args: None)
    monkeypatch.setattr(zp, "_resolve_session_id", lambda *args, **kwargs: None)
    monkeypatch.setattr(zp, "_resolve_caller_class", lambda *args, **kwargs: "internal")
    monkeypatch.setattr(zp, "_flat_select_provider", None, raising=False)

    import flat_router
    monkeypatch.setattr(flat_router, "select_provider", lambda **kwargs: [])
    dialled = []
    monkeypatch.setattr(flat_router, "_dispatch_to_provider", lambda *args, **kwargs: dialled.append(args))
    monkeypatch.setattr(zp, "_egress_health_hint", lambda: None)
    monkeypatch.setattr(zp, "_reset_all_latches", lambda *args: None)
    monkeypatch.setattr(zp, "_record_provider_exhaustion", lambda *args: None)
    monkeypatch.setattr(zp, "_log_auto_triage", lambda *args: None)
    monkeypatch.setattr(zp, "_model_family", lambda *args: None)

    # Bind the real Handler method to a deliberately tiny HTTP test double.
    zp.Handler._proxy(h)
    assert h.status == 503
    assert dialled == []
    payload = json.loads(h.body)
    assert payload["model"] == "tier/fleet-3"
    assert payload["error"] == "qualified tier pool unavailable (flat router)"
    assert payload["qualified_tier_pool_unavailable"] is True
