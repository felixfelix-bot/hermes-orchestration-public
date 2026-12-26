#!/usr/bin/env python3
"""Attribution tests for a swallowed dispatch failure (t_ec4ad19d item 1).

Measured problem (run 433, 2026-09-23): the `ours` lane latched as a
`server` failure — `key_health.healthy=0`, `anomaly_events` "ours server
failure #1/#2" — yet `journalctl -u zai-proxy | grep ours` returned ZERO lines
over hours, because the exception that produced the latch was swallowed at two
sites in zai_proxy.py and one in flat_router.py. These tests pin the
attribution: every latch now names the cause in the journal AND in the
anomaly detail, and `_mark_key_server_error` keeps its flat-30s semantics.

Run: ~/.hermes/hermes-agent/venv/bin/python -m pytest scripts/engine/test_key_failure_attribution.py -q
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _load(name: str):
    mod = sys.modules.get(name)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


zp = _load("zai_proxy")
fr = _load("flat_router")


class _Wire:
    def __init__(self, sink: bytearray):
        self._sink = sink

    def write(self, b):
        self._sink.extend(b)

    def flush(self):
        pass


class _Handler(zp.Handler):
    """Handler stub: captures status/headers/body instead of a socket."""

    def __init__(self, body: bytes = b'{"model":"glm-5.3","messages":[{"role":"user","content":"hi"}]}',
                 path: str = "/v1/chat/completions", headers: dict | None = None):
        self.path = path
        self.command = "POST"
        self.headers = {"Content-Type": "application/json",
                        "Content-Length": str(len(body))}
        self.headers.update(headers or {})
        self.rfile = io.BytesIO(body)
        self.client_address = ("127.0.0.1", 0)
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        self._response_started = False
        self.statuses: list[int] = []
        self.sent_headers: list[tuple[str, str]] = []
        self.wire = bytearray()
        self.wfile = _Wire(self.wire)

    def send_response(self, code, message=None):
        self.statuses.append(int(code))

    def send_header(self, keyword, value):
        self.sent_headers.append((str(keyword), str(value)))

    def end_headers(self):
        pass


class _Anomalies:
    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, severity, category, title, detail, key_name=None):
        self.calls.append({"severity": severity, "category": category,
                           "title": title, "detail": detail, "key_name": key_name})


@pytest.fixture
def key_env(monkeypatch):
    """Isolate the module's side effects (health DB mirror, anomaly DB, ledger)."""
    anom = _Anomalies()
    monkeypatch.setattr(zp, "_log_anomaly", anom)
    monkeypatch.setattr(zp, "_log_key_health", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_garbage_check", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_mark_key_healthy", lambda name: None)
    monkeypatch.setattr(zp, "_rate_limit_predictor", None)
    monkeypatch.setattr(zp, "KEYS", {"ours": "test-key"})
    monkeypatch.setattr(zp, "UPSTREAM", "https://upstream.invalid/api/coding/paas/v4")
    zp._zai_key_health.clear()
    zp._router_state.delivery_events.clear()
    yield anom
    zp._zai_key_health.clear()
    zp._router_state.delivery_events.clear()


def _raising(exc: BaseException):
    def _urlopen(*_a, **_k):
        raise exc
    return _urlopen


# ── site 1: the bare `except Exception` in _try_zai_key ─────────────────────
def test_unexpected_exception_names_the_cause(key_env, monkeypatch, capsys):
    exc = ConnectionResetError("connection reset by peer")
    monkeypatch.setattr(urllib.request, "urlopen", _raising(exc))
    handler = _Handler()

    assert handler._try_zai_key("ours", b"{}", "glm-5.3",
                                bytearray(), 0.0) is False

    out = capsys.readouterr().out
    assert "[zai] ours dispatch failed: ConnectionResetError: connection reset by peer" in out
    assert "[key-health] ours server failure #1 (backoff 30s)" in out
    assert "ConnectionResetError: connection reset by peer" in out

    # anomaly detail names the exception (the dashboard-visible half)
    assert len(key_env.calls) == 1
    call = key_env.calls[0]
    assert call["category"] == "key_backoff"
    assert call["title"] == "ours server failure #1"
    assert call["key_name"] == "ours"
    assert "error_type=server" in call["detail"]
    assert "detail=ConnectionResetError: connection reset by peer" in call["detail"]

    # latch semantics unchanged: flat 30s, error_type=server, in-memory cause
    h = zp._zai_key_health["ours"]
    assert h["healthy"] is False
    assert h["last_error_type"] == "server"
    assert h["backoff_seconds"] == zp._SERVER_ERROR_BACKOFF_SECONDS == 30
    assert h["consecutive_failures"] == 1
    assert h["last_error_detail"] == "ConnectionResetError: connection reset by peer"


def test_generic_exception_is_attributed(key_env, monkeypatch, capsys):
    monkeypatch.setattr(urllib.request, "urlopen", _raising(RuntimeError("boom")))
    handler = _Handler()
    assert handler._try_zai_key("ours", b"{}", "glm-5.3", bytearray(), 0.0) is False
    out = capsys.readouterr().out
    assert "RuntimeError: boom" in out
    assert "detail=RuntimeError: boom" in key_env.calls[0]["detail"]


# ── site 1b: the 5xx HTTPError branch ───────────────────────────────────────
def test_upstream_503_is_attributed(key_env, monkeypatch, capsys):
    def _urlopen_raw(*_a, **_k):
        raise urllib.error.HTTPError("https://upstream.invalid", 503,
                                     "Service Unavailable", {}, io.BytesIO(b"{}"))
    monkeypatch.setattr(urllib.request, "urlopen", _urlopen_raw)
    handler = _Handler()
    assert handler._try_zai_key("ours", b"{}", "glm-5.3", bytearray(), 0.0) is False
    out = capsys.readouterr().out
    assert "[key-health] ours server failure #1 (backoff 30s) — HTTP 503" in out
    assert "detail=HTTP 503" in key_env.calls[0]["detail"]
    assert zp._zai_key_health["ours"]["backoff_seconds"] == 30


# ── site 2: flat_router._dispatch_to_provider's silent swallow ──────────────
def test_flat_dispatch_helper_logs_exception(monkeypatch, capsys):
    def _boom(name):
        def _fn(*_a, **_k):
            raise RuntimeError("dispatch layer boom")
        return _fn
    monkeypatch.setattr(fr, "_make_dispatch_fn", _boom)
    assert fr._dispatch_to_provider(object(), "ours", b"{}", "glm-5.3",
                                    bytearray(), 0.0) is False
    out = capsys.readouterr().out
    assert "[flat-router] ours dispatch raised RuntimeError: dispatch layer boom" in out


# ── site 3: the candidate wrapper inside Handler._proxy() ───────────────────
class _Cand:
    def __init__(self, name: str):
        self.name = name
        self.model = None
        self.effective_cost = 1.0
        self.dispatch_fn = object()


def test_candidate_wrapper_logs_dispatch_exception(monkeypatch, capsys):
    def _boom(*_a, **_k):
        raise RuntimeError("candidate boom")
    monkeypatch.setattr(fr, "select_provider", lambda *a, **k: [_Cand("ours")])
    monkeypatch.setattr(fr, "_dispatch_to_provider", _boom)
    monkeypatch.setattr(fr, "shadow_compare", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_log_key_decision", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_mark_key_failure", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_log_anomaly", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_reset_all_latches", lambda *a, **k: None)
    # Route determination must not depend on live operator kill-switch files.
    _real_exists = zp.os.path.exists
    monkeypatch.setattr(zp.os.path, "exists", lambda p: False if (
        "disable_flat_router" in str(p) or "emergency_ollama_only" in str(p)
    ) else _real_exists(p))
    handler = _Handler()
    handler._proxy()
    out = capsys.readouterr().out
    assert "[flat-router] ours dispatch raised RuntimeError: candidate boom" in out
    assert handler.statuses == [503], handler.statuses
