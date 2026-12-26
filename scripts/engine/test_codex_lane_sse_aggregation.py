#!/usr/bin/env python3
"""Regression tests for codex_lane SSE aggregation.

The Codex Responses backend streams text via ``response.output_text.delta``
events; the terminal ``response.completed`` frame does NOT always carry the
assembled output (observed 2026-10-06 for gpt-6-luna and gpt-6-astra).  The
code path ``collect_responses_from_sse -> responses_to_chat_completion`` must
recover the text from the stream rather than return an empty completion.
"""
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import codex_lane as cl


def _sse(event_type: str, payload: dict) -> bytes:
    return (
        f"event: {event_type}\n"
        f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    ).encode()


def _stream_with_empty_completed_frame(tool_call: bool = False) -> bytes:
    """A minimal SSE stream matching the live gpt-6-luna response shape."""
    out = b""
    out += _sse("response.created", {"type": "response.created", "response": {"id": "r-test", "status": "in_progress"}})
    out += _sse("response.in_progress", {"type": "response.in_progress", "response": {"id": "r-test", "status": "in_progress"}})
    msg_id = "msg_test_123"
    out += _sse("response.output_item.added", {"type": "response.output_item.added", "item": {"id": msg_id, "type": "message", "role": "assistant", "content": []}, "output_index": 0})
    out += _sse("response.content_part.added", {"type": "response.content_part.added", "item_id": msg_id, "content_index": 0, "part": {"type": "output_text", "text": ""}})
    if tool_call:
        # Interleave a tool call item (a second output item)
        tool_id = "fc_test_456"
        out += _sse("response.output_item.added", {"type": "response.output_item.added", "item": {"id": tool_id, "type": "function_call", "name": "get_weather", "arguments": "", "call_id": tool_id}, "output_index": 1})
        out += _sse("response.function_call_arguments.delta", {"type": "response.function_call_arguments.delta", "item_id": tool_id, "delta": '{"city": "Berlin"}'})
        out += _sse("response.output_item.done", {"type": "response.output_item.done", "item": {"id": tool_id, "type": "function_call", "name": "get_weather", "arguments": '{"city": "Berlin"}', "call_id": tool_id}})
    out += _sse("response.output_text.delta", {"type": "response.output_text.delta", "delta": "Hello"})
    out += _sse("response.output_text.delta", {"type": "response.output_text.delta", "delta": " world"})
    out += _sse("response.output_text.done", {"type": "response.output_text.done", "item_id": msg_id})
    out += _sse("response.content_part.done", {"type": "response.content_part.done", "item_id": msg_id, "content_index": 0, "part": {"type": "output_text", "text": "Hello world"}})
    out += _sse("response.output_item.done", {"type": "response.output_item.done", "item": {"id": msg_id, "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "Hello world"}]}})
    out += _sse("response.completed", {"type": "response.completed", "response": {"id": "r-test", "object": "response", "created_at": 1791303378, "status": "completed", "output": [], "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}}})
    return out


def test_collect_responses_backfills_output_from_done_items():
    raw = _stream_with_empty_completed_frame()
    resp = cl.collect_responses_from_sse(raw)
    assert resp.get("status") == "completed"
    assert cl._extract_output_text(resp) == "Hello world"


def test_responses_to_chat_completion_returns_text_when_completed_output_is_empty():
    raw = _stream_with_empty_completed_frame()
    resp = cl.collect_responses_from_sse(raw)
    comp = cl.responses_to_chat_completion(resp, "gpt-6-luna")
    assert comp["choices"][0]["message"]["content"] == "Hello world"
    assert comp["usage"]["prompt_tokens"] == 10
    assert comp["usage"]["completion_tokens"] == 2


def test_tool_calls_preserved_when_output_frame_is_empty():
    raw = _stream_with_empty_completed_frame(tool_call=True)
    resp = cl.collect_responses_from_sse(raw)
    comp = cl.responses_to_chat_completion(resp, "gpt-6-luna")
    assert comp["choices"][0]["message"]["content"] == "Hello world"
    tool_calls = comp["choices"][0]["message"].get("tool_calls", [])
    assert len(tool_calls) == 1
    assert tool_calls[0]["function"]["name"] == "get_weather"


def test_collect_responses_uses_delta_fallback_when_no_done_items():
    """If the backend omits output_item.done entirely, deltas still rescue it."""
    out = b""
    out += _sse("response.output_text.delta", {"type": "response.output_text.delta", "delta": "Fallback"})
    out += _sse("response.completed", {"type": "response.completed", "response": {"id": "r-test", "status": "completed", "output": []}})
    resp = cl.collect_responses_from_sse(out)
    assert cl._extract_output_text(resp) == "Fallback"


def test_old_backend_with_prefilled_output_still_works():
    """When the terminal frame already carries output text, do not corrupt it."""
    out = b""
    out += _sse("response.completed", {"type": "response.completed", "response": {"id": "r-test", "status": "completed", "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Old style"}]}]}})
    resp = cl.collect_responses_from_sse(out)
    assert cl._extract_output_text(resp) == "Old style"
