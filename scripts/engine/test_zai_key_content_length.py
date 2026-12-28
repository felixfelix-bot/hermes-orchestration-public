#!/usr/bin/env python3
"""Regression tests for the FIX-1 body rewrite in ``Handler._try_zai_key``
(t_ec4ad19d item 3 — cold review of e4bcc546 found this hunk untested).

What is pinned: when the proxy injects ``reasoning_content`` into ``content``
and re-serialises ``full_body``, the response the client receives must carry a
Content-Length that matches the bytes actually written:

  * exactly ONE Content-Length header (the stale upstream value must not be
    forwarded as a second one),
  * its value == len(body written to the socket),
  * the body parses as JSON (the client was not handed a truncated document),

and for the un-rewritten path the same invariant holds. The live signature of
the old bug: `curl` reported `Content-Length: 561` while the body ended
mid-`"usage": {"compl` — invalid JSON, with the remainder left in the socket to
corrupt the next keep-alive response.

Run: ~/.hermes/hermes-agent/venv/bin/python -m pytest scripts/engine/test_zai_key_content_length.py -q
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


def _load_zai_proxy():
    mod = sys.modules.get("zai_proxy")
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location("zai_proxy", HERE / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["zai_proxy"] = mod
    spec.loader.exec_module(mod)
    return mod


zp = _load_zai_proxy()

REASONING = "step by step " * 40


class _Headers:
    """Minimal mapping with the ``items()`` shape the proxy iterates."""

    def __init__(self, data: dict):
        self._data = {k: str(v) for k, v in data.items()}

    def items(self):
        return list(self._data.items())

    def get(self, key, default=None):
        return self._data.get(key, default)


class _FakeUpstream:
    """``urlopen`` stand-in: a read-once response with upstream headers."""

    def __init__(self, body: bytes, content_length: int, status: int = 200):
        self._body = body
        self.status = status
        self.headers = _Headers({"Content-Type": "application/json",
                                 "Content-Length": content_length,
                                 "X-Upstream-Marker": "zai"})

    def read(self, _n=None):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Wire:
    def __init__(self, sink: bytearray):
        self._sink = sink

    def write(self, b):
        self._sink.extend(b)

    def flush(self):
        pass


class _CaptureHandler(zp.Handler):
    """A Handler wired to capture the exact HTTP response the client sees."""

    def __init__(self, path: str = "/v1/chat/completions"):
        self.path = path
        self.command = "POST"
        self.headers = {"Content-Type": "application/json"}
        self.rfile = io.BytesIO(b"")
        self.client_address = ("127.0.0.1", 0)
        self.request_version = "HTTP/1.1"
        self.close_connection = True
        self._response_started = False
        self.statuses: list[int] = []
        self.sent_headers: list[tuple[str, str]] = []
        self.wire = bytearray()
        self.wfile = _Wire(self.wire)

    # BaseHTTPRequestHandler's wire writers are replaced by recorders.
    def send_response(self, code, message=None):  # noqa: D102
        self.statuses.append(int(code))

    def send_header(self, keyword, value):  # noqa: D102
        self.sent_headers.append((str(keyword), str(value)))

    def end_headers(self):  # noqa: D102
        pass


def _content_lengths(handler: _CaptureHandler) -> list[str]:
    return [v for k, v in handler.sent_headers if k.lower() == "content-length"]


@pytest.fixture
def proxy(monkeypatch):
    """Isolate the module's outward side effects (ledger, health DB, stdout)."""
    monkeypatch.setattr(zp, "KEYS", {"ours": "test-key"})
    monkeypatch.setattr(zp, "UPSTREAM", "https://upstream.invalid/api/coding/paas/v4")
    monkeypatch.setattr(zp, "_garbage_check", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_mark_key_healthy", lambda name: None)
    monkeypatch.setattr(zp, "_log_key_health", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_log_anomaly", lambda *a, **k: None)
    monkeypatch.setattr(zp, "_rate_limit_predictor", None)
    zp._zai_key_health.clear()
    yield zp
    zp._zai_key_health.clear()


def _run(handler: _CaptureHandler, monkeypatch, fake) -> bool:
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: fake)
    return handler._try_zai_key("ours", b'{"model":"glm-5.3"}', "glm-5.3",
                                bytearray(), 0.0)


def test_reasoning_injection_recomputes_content_length(proxy, monkeypatch):
    """The rewritten body's length is what the client is told to read."""
    payload = {
        "id": "chatcmpl-x", "object": "chat.completion", "model": "glm-5.3",
        "choices": [{"index": 0, "finish_reason": "length",
                     "message": {"role": "assistant", "content": "",
                                 "reasoning_content": REASONING}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }
    upstream_body = json.dumps(payload).encode()
    handler = _CaptureHandler()
    assert _run(handler, monkeypatch,
                _FakeUpstream(upstream_body, len(upstream_body))) is True

    written = bytes(handler.wire)
    lengths = _content_lengths(handler)
    assert len(lengths) == 1, f"exactly one Content-Length, got {lengths}"
    assert int(lengths[0]) == len(written)

    # the stale upstream length was NOT forwarded (injection made the body longer)
    rewritten = json.loads(written)                 # parses => not truncated
    injected = rewritten["choices"][0]["message"]["content"]
    assert injected == REASONING
    assert written != upstream_body
    assert int(lengths[0]) != len(upstream_body)


def test_forwarded_upstream_content_length_is_never_forwarded(proxy, monkeypatch):
    """A deliberately WRONG upstream length must not reach the client."""
    payload = {"choices": [{"message": {"content": "", "reasoning_content": "r" * 300},
                            "finish_reason": "stop"}],
               "usage": {"total_tokens": 3}}
    upstream_body = json.dumps(payload).encode()
    handler = _CaptureHandler()
    assert _run(handler, monkeypatch,
                _FakeUpstream(upstream_body, 42)) is True   # stale: 42
    lengths = _content_lengths(handler)
    assert len(lengths) == 1
    assert int(lengths[0]) == len(bytes(handler.wire)) != 42


def test_normal_response_keeps_header_in_step_with_body(proxy, monkeypatch):
    payload = {"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
               "usage": {"total_tokens": 4}}
    upstream_body = json.dumps(payload).encode()
    handler = _CaptureHandler()
    assert _run(handler, monkeypatch,
                _FakeUpstream(upstream_body, len(upstream_body))) is True
    written = bytes(handler.wire)
    assert json.loads(written)["choices"][0]["message"]["content"] == "hello"
    lengths = _content_lengths(handler)
    assert lengths == [str(len(written))]


def test_transfer_encoding_and_connection_are_not_forwarded(proxy, monkeypatch):
    """Keep-alive framing headers stay the proxy's own business."""
    payload = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}
    body = json.dumps(payload).encode()
    fake = _FakeUpstream(body, len(body))
    fake.headers = _Headers({"Content-Type": "application/json",
                             "Transfer-Encoding": "chunked",
                             "Connection": "keep-alive"})
    handler = _CaptureHandler()
    assert _run(handler, monkeypatch, fake) is True
    names = {k.lower() for k, _ in handler.sent_headers}
    assert "transfer-encoding" not in names
    assert "connection" not in names
    assert _content_lengths(handler) == [str(len(bytes(handler.wire)))]
