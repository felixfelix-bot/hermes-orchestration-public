#!/usr/bin/env python3
"""t_7b67c71e — a CLIENT-shaped 4xx must not bench a lane.

Root cause of the 2026-10-12 lane starvation: `api.deepseek.com` (and any
strict upstream) returns **HTTP 400** for request-content errors that have
nothing to do with the lane's health:

  * "An assistant message with 'tool_calls' must be followed by tool messages
     responding to each 'tool_call_id'"  (agent compaction drops a tool result)
  * "The `reasoning_content` in the thinking mode must be passed back to the
     API"                                (thinking-model replay mismatch)
  * "Prompt must contain the word 'json' ... response_format json_object"

Every such 400 used to fall through to the flat-router candidate loop's
unconditional `_mark_key_failure(<lane>, "dispatch_fail")`, arming a 30 s
LANE-WIDE backoff. Agent traffic emits these constantly, so the cheapest lane
(deepseek, $0.07/M) was benched almost permanently, its Kalman went quiet, the
priced pool emptied and every request paid the last-resort cascade.

`_classify_upstream_4xx` is the pure classifier: request-shaped errors are the
CLIENT's fault and must be surfaced to the caller as a 400 WITHOUT any lane
health mutation; only lane-shaped 4xx (unknown/unserved model on THIS lane,
auth-ish) are lane faults.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def _load_zai_proxy():
    if str(ENG) not in sys.path:
        sys.path.insert(0, str(ENG))
    spec = importlib.util.spec_from_file_location("zp_4xx_test", ENG / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["zp_4xx_test"] = mod
    spec.loader.exec_module(mod)
    return mod


ZP = _load_zai_proxy()

REQ_SHAPED = [
    ("tool_call pairing",
     '{"error":{"message":"An assistant message with \'tool_calls\' must be '
     'followed by tool messages responding to each \'tool_call_id\'. '
     '(insufficient tool messages following tool_calls message)"}}'),
    ("thinking replay",
     '{"error":{"message":"The `reasoning_content` in the thinking mode must '
     'be passed back to the API."}}'),
    ("json-mode prompt",
     '{"error":{"message":"Prompt must contain the word \'json\' in some form '
     'to use \'response_format\' of type \'json_object\'."}}'),
    ("empty messages",
     '{"error":{"message":"Empty input messages"}}'),
    ("deserialize",
     '{"error":{"message":"Failed to deserialize the JSON body into the target '
     'type: messages: invalid type: null, expected a sequence"}}'),
]

LANE_SHAPED = [
    ("unserved model on this lane",
     '{"error":{"message":"The supported API model names are deepseek-flash, '
     'deepseek-v4-pro, but you passed deepseek/deepseek-v4-pro."}}'),
    ("unknown model",
     '{"error":{"message":"Model not found: whatever-9000"}}'),
    ("auth-ish 400",
     '{"error":{"message":"Authentication Fails (auth header format should be '
     'Bearer sk-...)"}}'),
]

for label, payload in REQ_SHAPED:
    kind = ZP._classify_upstream_4xx(400, payload)
    check(f"request-shaped: {label} -> {kind!r}", kind == "request")

for label, payload in LANE_SHAPED:
    kind = ZP._classify_upstream_4xx(400, payload)
    check(f"lane-shaped: {label} -> {kind!r}", kind == "lane")

# A 422 deserialize error is also a request-shape error.
check("422 deserialize -> request",
      ZP._classify_upstream_4xx(422, REQ_SHAPED[4][1]) == "request")

# Unknown/unparseable body: DO NOT remove the lane's protection -> treat as lane.
check("unparseable body -> lane (fail-safe)",
      ZP._classify_upstream_4xx(400, "not json at all") == "lane")
check("empty body -> lane (fail-safe)",
      ZP._classify_upstream_4xx(400, "") == "lane")

# 404 on a model endpoint is lane-shaped (the lane cannot serve what we asked).
check("404 -> lane",
      ZP._classify_upstream_4xx(404, '{"error":{"message":"not found"}}') == "lane")

# ── Integration: _try_external_single must NOT bench the lane on a
#    request-shaped 400, and MUST flag it for the candidate loop. ───────────
import io
import json as _json
import urllib.error as _ue
import urllib.request as _ur


class _Handler:
    """Minimal stand-in for the proxy Handler: records the flag + calls."""
    _caller_class = "internal"

    def __init__(self):
        self._upstream_request_shaped = None
        self._response_started = False
        self._session_id = None
        self._task_type = None


def _install_fake_upstream(payload: str, code: int):
    def _fake_urlopen(req, timeout=None, context=None):
        raise _ue.HTTPError(req.full_url, code, "err", {},
                            io.BytesIO(payload.encode()))
    return _fake_urlopen


_orig_urlopen = _ur.urlopen
_orig_mark = ZP._mark_key_failure
_orig_unfunded = ZP._mark_unfunded
_orig_exhausted = ZP._mark_key_exhausted

_benched: list = []
ZP._mark_key_failure = lambda n, k: _benched.append((n, k))
ZP._mark_unfunded = lambda n: _benched.append((n, "unfunded"))
ZP._mark_key_exhausted = lambda n: _benched.append((n, "exhausted"))

# Ensure a key + base_url exist for the lane under test.
ZP.EXTERNAL_PROVIDERS["deepseek"] = {
    "base_url": "https://api.deepseek.com", "key": "sk-test",
}
ZP._PROVIDER_MODEL_NAMES.setdefault("deepseek", {})[
    "deepseek/deepseek-flash"] = "deepseek-flash"

try:
    # (a) REQUEST-shaped 400 -> flag set, NO bench.
    _benched.clear()
    _ur.urlopen = _install_fake_upstream(
        '{"error":{"message":"An assistant message with \'tool_calls\' must be '
        'followed by tool messages responding to each \'tool_call_id\'."}}', 400)
    h = _Handler()
    ok = ZP.Handler._try_external_single(
        h, "deepseek",
        _json.dumps({"model": "deepseek/deepseek-flash",
                     "messages": [{"role": "user", "content": "hi"}]}).encode(),
        "deepseek/deepseek-flash", bytearray(), 0.0)
    check("req400 returns False", ok is False)
    check("req400 flag set", isinstance(h._upstream_request_shaped, dict))
    check("req400 flag code 400",
          (h._upstream_request_shaped or {}).get("code") == 400)
    check("req400 did NOT bench lane", _benched == [])

    # (b) LANE-shaped 400 -> no request flag (legacy path preserved).
    _benched.clear()
    _ur.urlopen = _install_fake_upstream(
        '{"error":{"message":"The supported API model names are deepseek-flash, '
        'deepseek-v4-pro, but you passed deepseek/deepseek-v4-pro."}}', 400)
    h2 = _Handler()
    ZP.Handler._try_external_single(
        h2, "deepseek",
        _json.dumps({"model": "deepseek/deepseek-flash",
                     "messages": [{"role": "user", "content": "hi"}]}).encode(),
        "deepseek/deepseek-flash", bytearray(), 0.0)
    check("lane400 no request flag", h2._upstream_request_shaped is None)
finally:
    _ur.urlopen = _orig_urlopen
    ZP._mark_key_failure = _orig_mark
    ZP._mark_unfunded = _orig_unfunded
    ZP._mark_key_exhausted = _orig_exhausted

# ── _request_shaped_client_error: pure builder for the surfaced 4xx ────────
_c, _b = ZP._request_shaped_client_error({
    "code": 400, "provider": "deepseek",
    "body": '{"error":{"message":"An assistant message with \'tool_calls\' must '
            'be followed by tool messages."}}'})
check("client_err code preserved", _c == 400)
check("client_err provider echoed", _json.loads(_b)["error"]["provider"] == "deepseek")
check("client_err message preserved",
      "tool_calls" in _json.loads(_b)["error"]["message"])
check("client_err type", _json.loads(_b)["error"]["type"] == "invalid_request_error")

# unparseable upstream body -> generic message, still a 400 (never raises)
_c2, _b2 = ZP._request_shaped_client_error(
    {"code": 400, "provider": "x", "body": "<html>nope</html>"})
check("client_err generic fallback", _c2 == 400 and
      "rejected the request body" in _json.loads(_b2)["error"]["message"])
_c3, _b3 = ZP._request_shaped_client_error(None)
check("client_err None-safe", _c3 == 400 and _json.loads(_b3)["error"]["code"]
      == "upstream_request_shaped")

print(f"\n{PASS} checks passed")