#!/usr/bin/env python3
"""P0: fold the Codex Responses SSE stream into a terminal object.

Codex is streaming-only; a non-stream client is served by aggregating the SSE
and translating once. These tests pin that folding.
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pytest  # noqa: E402

import codex_lane as cl  # noqa: E402


def _sse(event: str, **kw) -> bytes:
    return b"data: " + json.dumps({"type": event, **kw}).encode() + b"\n\n"


def test_completed_event_returns_response_object():
    raw = _sse("response.created", response={"id": "r0"}) + _sse(
        "response.completed",
        response={"id": "r1", "model": "gpt-5.5", "status": "completed",
                  "output": [{"type": "message", "content": [
                      {"type": "output_text", "text": "hello"}]}],
                  "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}})
    resp = cl.collect_responses_from_sse(raw)
    assert resp["id"] == "r1"
    completion = cl.responses_to_chat_completion(resp, "gpt-5.5")
    assert completion["choices"][0]["message"]["content"] == "hello"
    assert completion["usage"]["total_tokens"] == 5


def test_truncated_stream_synthesizes_output_from_deltas():
    raw = _sse("response.output_text.delta", delta="He") + \
        _sse("response.output_text.delta", delta="llo")
    resp = cl.collect_responses_from_sse(raw)
    assert "Hello" in json.dumps(resp)


def test_error_event_raises():
    with pytest.raises(cl.CodexRequestError):
        cl.collect_responses_from_sse(_sse("error", message="boom"))


def test_failed_event_raises():
    with pytest.raises(cl.CodexRequestError):
        cl.collect_responses_from_sse(_sse("response.failed", response={"error": {"message": "nope"}}))


def test_empty_stream_raises():
    with pytest.raises(cl.CodexRequestError):
        cl.collect_responses_from_sse(b"")
