"""Tests for the empty-tool_calls request sanitizer (2026-10-13).

DeepSeek rejects an assistant message with `tool_calls: []`
(400 "empty array; Expected an array with minimum length 1"). Observed live on
a resumed goal session. The proxy must strip it before forwarding.
"""
from __future__ import annotations
import importlib.util, json, pathlib, sys

ENGINE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(ENGINE))
_spec = importlib.util.spec_from_file_location("zp_etc", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(_spec); sys.modules["zp_etc"] = zp
_spec.loader.exec_module(zp)


def _body(msgs):
    return json.dumps({"model": "x", "messages": msgs}).encode()


def test_strips_empty_tool_calls_on_assistant():
    b = _body([{"role": "assistant", "content": "hi", "tool_calls": []},
               {"role": "user", "content": "go"}])
    out = json.loads(zp._sanitize_empty_tool_calls(b))
    assert "tool_calls" not in out["messages"][0]
    assert out["messages"][1] == {"role": "user", "content": "go"}


def test_keeps_nonempty_tool_calls():
    b = _body([{"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]}])
    out = json.loads(zp._sanitize_empty_tool_calls(b))
    assert out["messages"][0]["tool_calls"] == [{"id": "1"}]


def test_unchanged_when_no_empty_arrays():
    b = _body([{"role": "user", "content": "x"}])
    assert zp._sanitize_empty_tool_calls(b) == b


def test_malformed_body_passthrough():
    assert zp._sanitize_empty_tool_calls(b"not json") == b"not json"
    assert zp._sanitize_empty_tool_calls(b"") == b""
