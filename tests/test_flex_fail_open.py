#!/usr/bin/env python3
"""Flex fail-open (2026-10-12): a rejected flex dial must not fail the request.

DeepInfra's `service_tier:"flex"` is best-effort — the vendor docs say it may
wait up to 10 minutes and can return 429. The fail-open contract (PLAN §3,
t_4930ff96 acceptance): when a flex-annotated dial is rejected, the SAME lane
is retried ONCE at standard tier before the candidate queue advances.

These tests exercise the production dial path (`Handler._try_external_single`)
with a scripted `urllib.request.urlopen`, repo pattern from
scripts/engine/test_user_agent_headers.py:
  * 429 on the flex dial -> one standard-tier retry on the SAME lane, and the
    retry body carries NO service_tier field.
  * a standard dial that is rejected (flex not applied) is NOT retried on the
    same lane — the candidate queue advances (return False).
  * the same-lane retry happens at most ONCE (a second 429 surfaces).
  * a timeout (socket.timeout) before any byte is committed returns False so
    the caller advances the queue — it never hangs or loops.
"""
from __future__ import annotations

import io
import json
import socket
import sys
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "engine"))
sys.path.insert(0, str(ROOT / "scripts" / "engine" / "src"))

zai = pytest.importorskip("zai_proxy")

POL = {
    "enabled": True,
    "flex_lanes": ["deepinfra"],
    "classes": {"async": "flex", "internal": "standard", "sold": "standard",
                "interactive": "standard", "priority": "priority",
                "aux": "standard"},
}

UPSTREAM_OK = json.dumps({
    "id": "chatcmpl-test", "object": "chat.completion",
    "choices": [{"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant",
                             "content": "hello from the lane"}}],
    "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
}).encode()


class _Resp:
    """Minimal urlopen() return stand-in."""

    status = 200
    headers = {"content-type": "application/json"}

    def read(self, *a, **kw):
        return UPSTREAM_OK

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _make_fake_self():
    """Minimal object Handler methods accept as ``self`` (repo pattern)."""
    h = MagicMock()
    h.send_response = Mock()
    h.send_header = Mock()
    h.end_headers = Mock()
    h.wfile = MagicMock()
    h.wfile.flush = Mock()
    h._spend_recorded = False
    h._session_id = None
    h._task_type = None
    h._response_started = False
    h._caller_class = "async"
    return h


def _make_dial_plan():
    """Capture every Request the dial path constructs (url + body)."""
    calls = []

    real_Request = urllib.request.Request

    def _fake_Request(url, data=None, *a, **kw):
        calls.append({"url": url, "body": json.loads(data or b"{}")})
        return real_Request(url, data=data, *a, **kw)

    return calls, _fake_Request


def _http_error(code):
    e = urllib.error.HTTPError(
        url="https://api.deepinfra.com/v1/chat/completions", code=code,
        msg="boom", hdrs={}, fp=io.BytesIO(b"{}"))
    return e


@pytest.fixture
def flex_on(monkeypatch):
    monkeypatch.setattr(zai, "_flex_enabled", lambda: True)
    monkeypatch.setattr(zai, "_flex_policy", lambda: POL)


@pytest.fixture
def deepinfra_lane(monkeypatch, tmp_path):
    """A keyed deepinfra EXTERNAL_PROVIDERS entry; side effects neutralised."""
    monkeypatch.setitem(zai.EXTERNAL_PROVIDERS, "deepinfra", {
        "base_url": "https://api.deepinfra.com/v1",
        "key": "test-deepinfra-key-0000",
    })
    for fn in ("_mark_funded", "_mark_key_healthy", "_record_spend",
               "_garbage_check", "_log_api_call", "_log_key_decision",
               "_mark_key_exhausted", "_mark_key_failure", "_mark_unfunded",
               "_record_delivery", "_deduct_deepinfra_balance"):
        monkeypatch.setattr(zai, fn, lambda *a, **kw: None, raising=False)
    zai._LIVE_ROUTER = None
    zai._PROFIT_TRACKER = None
    yield
    zai._LIVE_ROUTER = None
    zai._PROFIT_TRACKER = None


def _dial(h, script):
    """Run one _try_external_single dial with a scripted urlopen.

    ``script`` is a list: int -> raise HTTPError(code); Exception instance ->
    raise it; anything else -> success (_Resp). Returns (ok, captured_requests).
    """
    calls, fake_req = _make_dial_plan()
    steps = iter(script)

    def _fake_urlopen(req, timeout=None):
        step = next(steps)
        if isinstance(step, int):
            raise _http_error(step)
        if isinstance(step, Exception):
            raise step
        return _Resp()

    with patch.object(zai.urllib.request, "Request", fake_req):
        with patch.object(zai.urllib.request, "urlopen", _fake_urlopen):
            buf = bytearray()
            try:
                ok = zai.Handler._try_external_single(
                    h, "deepinfra",
                    json.dumps({"model": "deepseek/deepseek-flash",
                                "messages": [{"role": "user",
                                              "content": "hi"}]}).encode(),
                    "deepseek/deepseek-flash", buf, t0=0.0)
            except Exception:
                ok = False
    return ok, calls


class _OkResp(_Resp):
    pass


def test_flex_429_retries_same_lane_standard(flex_on, deepinfra_lane):
    """The core fail-open proof: 429 on the flex dial -> ONE standard retry."""
    h = _make_fake_self()
    ok, calls = _dial(h, [429, "ok"])
    assert ok is True, "fail-open must deliver the request, not fail it"
    assert len(calls) == 2, "expected exactly flex-dial + standard-retry"
    assert calls[0]["body"].get("service_tier") == "flex"
    assert "service_tier" not in calls[1]["body"], \
        "the same-lane retry must be at STANDARD tier"


def test_flex_503_also_retries_standard(flex_on, deepinfra_lane):
    """503 is in the fail-open set: same-lane standard retry."""
    h = _make_fake_self()
    ok, calls = _dial(h, [503, "ok"])
    assert ok is True
    assert len(calls) == 2
    assert calls[1]["body"].get("service_tier") is None


def test_flex_retries_at_most_once(flex_on, deepinfra_lane):
    """A second 429 after the standard retry surfaces — no retry loop."""
    h = _make_fake_self()
    ok, calls = _dial(h, [429, 429])
    assert ok is False, "a persistently rejected lane must advance the queue"
    assert len(calls) == 2, "no third dial on the same lane"


def test_400_on_standard_dial_advances_queue(flex_on, deepinfra_lane):
    """flex not applied (internal class) -> a 400 is terminal for this lane."""
    h = _make_fake_self()
    h._caller_class = "internal"
    ok, calls = _dial(h, [400])
    assert ok is False
    assert len(calls) == 1, "standard dial must NOT be retried on this lane"


def test_flex_401_is_terminal(flex_on, dead_infra):
    """401/403 are auth failures, not flex rejections — no same-lane retry."""
    h = _make_fake_self()
    ok, calls = _dial(h, [401])
    assert ok is False
    assert len(calls) == 1, "401 is a dead key, not a flex rejection"


def test_flex_timeout_advances_queue(flex_on, deepinfra_lane):
    """A pre-commit timeout returns False (queue advances), never loops."""
    h = _make_fake_self()
    ok, calls = _dial(h, [socket.timeout("timed out")])
    assert ok is False
    assert len(calls) == 1


@pytest.fixture
def dead_infra(monkeypatch):
    monkeypatch.setitem(zai.EXTERNAL_PROVIDERS, "deepinfra", {
        "base_url": "https://api.deepinfra.com/v1",
        "key": "test-deepinfra-key-0000",
    })
    for fn in ("_mark_funded", "_mark_key_healthy", "_record_spend",
               "_garbage_check", "_log_api_call", "_log_key_decision",
               "_mark_key_exhausted", "_mark_key_failure", "_mark_unfunded",
               "_record_delivery", "_deduct_deepinfra_balance"):
        monkeypatch.setattr(zai, fn, lambda *a, **kw: None, raising=False)
    zai._LIVE_ROUTER = None
    zai._PROFIT_TRACKER = None
    yield
    zai._LIVE_ROUTER = None
    zai._PROFIT_TRACKER = None