#!/usr/bin/env python3
"""provider_probe must send a real User-Agent (Cloudflare bans Python-urllib).

Measured 2026-10-11 on node-a:

    opencode_go -> {"http": 403, "error": "HTTP 403", "ok": false,
                    "failure_streak": 6747, "success_streak": 0,
                    "healthy": false}
    _meta.tick == 6747

``failure_streak`` equalled the global tick counter, i.e. the lane had NEVER
once probed clean since it was added. A direct dial of the same lane with a
browser agent returned HTTP 200 and a real generation:

    GET  /zen/v1/models            default urllib UA -> 403 'error code: 1010'
    GET  /zen/v1/models            browser UA        -> 200
    POST /zen/v1/chat/completions  default urllib UA -> 403 'error code: 1010'
    POST /zen/v1/chat/completions  browser UA        -> 200

`error code: 1010` is Cloudflare refusing the client. `_req` set only
Authorization + Content-Type, so urllib supplied its default agent and the WAF
rejected every request. Consequence: a working flat-rate lane was priced +inf
by `_probe_says_unhealthy` and never routed to, which is one reason
`glm-5.3` reported `no_deliverable_lane` and agent turns fell back to a single
lane.

These tests pin the header so the regression cannot come back.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PROBE = REPO / "scripts" / "fleet" / "provider_probe.py"


@pytest.fixture()
def probe_mod():
    spec = importlib.util.spec_from_file_location("provider_probe_uatest", PROBE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _Resp:
    status = 200

    def read(self, *a, **k):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _headers_sent(mod, monkeypatch, url, **kw):
    """Run _req with urlopen stubbed; return the headers as sent AT CALL TIME.

    The snapshot is taken INSIDE the stub, not after ``_req`` returns. Reading
    ``req.headers`` afterwards would observe post-hoc mutation, so an
    implementation that called ``urlopen(req)`` first and added the User-Agent
    only afterwards would still look correct (cross-family review of PR #556,
    2026-10-11).
    """
    seen = {}

    def fake_urlopen(req, *a, **k):
        hdrs = {}
        for src in (getattr(req, "headers", None) or {},
                    getattr(req, "unredirected_hdrs", None) or {}):
            for k, v in src.items():
                hdrs[k.lower()] = v
        hdrs["__method__"] = req.get_method()
        seen["hdrs"] = hdrs
        return _Resp()

    monkeypatch.setattr(mod.urllib.request, "urlopen", fake_urlopen)
    mod._req(url, "x", **kw)

    assert "hdrs" in seen, "_req never reached urlopen"
    return seen["hdrs"]


def _assert_real_ua(mod, hdrs, what):
    """The header must be PRESENT, BROWSER-LIKE and EQUAL to the module constant.

    Rejecting only an empty header, or only the literal urllib default, would
    let ``User-Agent: x`` pass (cross-family review of PR #556, 2026-10-11).
    """
    ua = hdrs.get("user-agent")
    assert ua, (
        f"provider_probe._req sent no User-Agent on {what}. Cloudflare/opencode_go "
        f"rejects the urllib default with '403 error code: 1010', so the lane is "
        f"probed dead forever while it serves traffic fine."
    )
    assert "python-urllib" not in ua.lower(), (
        f"provider_probe._req still sends the urllib default User-Agent ({ua!r}) on "
        f"{what}; a WAF-fronted lane will 403 on every tick."
    )
    assert ua == mod.USER_AGENT, (
        f"provider_probe._req sent User-Agent {ua!r} on {what}, which is not the "
        f"module's USER_AGENT ({mod.USER_AGENT!r}); an arbitrary value does not "
        f"satisfy the WAF and would silently drift from the constant."
    )
    assert ua.startswith("Mozilla/"), (
        f"provider_probe._req sent User-Agent {ua!r} on {what}; a WAF-compatible "
        f"agent has to be browser-like."
    )


def test_get_sends_a_real_user_agent(probe_mod, monkeypatch):
    hdrs = _headers_sent(probe_mod, monkeypatch, "https://example.invalid/v1/models")
    assert hdrs["__method__"] == "GET"
    _assert_real_ua(probe_mod, hdrs, "the cheap GET probe")


def test_deep_generation_sends_a_real_user_agent(probe_mod, monkeypatch):
    hdrs = _headers_sent(
        probe_mod, monkeypatch, "https://example.invalid/v1/chat/completions",
        method="POST",
        body={"model": "m", "messages": [{"role": "user", "content": "hi"}],
              "max_tokens": 1, "stream": False},
    )
    assert hdrs["__method__"] == "POST"
    _assert_real_ua(probe_mod, hdrs, "the deep generation probe")


def test_auth_and_content_type_are_preserved(probe_mod, monkeypatch):
    hdrs = _headers_sent(probe_mod, monkeypatch, "https://example.invalid/v1/models")
    assert hdrs.get("authorization") == "Bearer x"
    assert hdrs.get("content-type") == "application/json"
