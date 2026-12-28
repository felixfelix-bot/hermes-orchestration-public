#!/usr/bin/env python3
"""Final router costs are injected only after response usage is available."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "engine" / "src" / "response_cost.py"


def _load():
    spec = importlib.util.spec_from_file_location("response_cost_test", SRC)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_non_stream_response_gets_final_cost_and_source():
    rc = _load()
    body = json.dumps({"choices": [{}], "usage": {"prompt_tokens": 3,
                      "completion_tokens": 2, "total_tokens": 5}}).encode()
    out = json.loads(rc.attach_cost(body, 0.000012, "estimated"))
    assert out["usage"]["cost"] == 0.000012
    assert out["usage"]["hermes_cost_source"] == "estimated"


def test_sse_only_final_usage_chunk_gets_cost():
    rc = _load()
    stream = (b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
              b'data: {"choices":[],"usage":{"total_tokens":2}}\n\n'
              b'data: [DONE]\n\n')
    out = rc.attach_cost(stream, 0.000004, "measured", stream=True)
    terminal = json.loads(out.split(b"\n\n")[1][6:])
    assert terminal["usage"]["cost"] == 0.000004
    assert terminal["usage"]["hermes_cost_source"] == "measured"
    assert out.count(b'"cost"') == 1


def test_cost_is_not_fabricated_when_unknown():
    rc = _load()
    body = b'{"usage":{"total_tokens":2}}'
    assert rc.attach_cost(body, None, None) == body


def test_sse_crlf_terminal_usage_gets_cost_and_preserves_framing():
    rc = _load()
    stream = (b'data: {"choices":[{"delta":{"content":"hi"}}]}\r\n\r\n'
              b'data: {"choices":[],"usage":{"total_tokens":2}}\r\n\r\n'
              b'data: [DONE]\r\n\r\n')
    out = rc.attach_cost(stream, 0.000004, "measured", stream=True)
    assert b'\r\n\r\n' in out
    terminal = json.loads(out.split(b"\r\n\r\n")[1][6:])
    assert terminal["usage"]["cost"] == 0.000004


def test_ollama_streaming_forwards_content_and_decorates_existing_terminal_usage():
    """SSE content frames remain live; only the real terminal usage frame is
    held briefly for post-ledger cost decoration, never invented."""
    proxy = (ROOT / "scripts" / "engine" / "zai_proxy.py").read_text()
    start = proxy.index("def _try_ollama_cloud")
    end = proxy.index("    # ── z.ai key dispatch", start)
    method = proxy[start:end]
    stream_start = method.index("else:\n                    # SSE must remain live")
    stream_end = method.index("                # Parse usage for spend tracking", stream_start)
    stream = method[stream_start:stream_end]
    assert "stream_terminal = None" in stream
    assert "has_usage" in stream
    assert "b\"\\r\\n\\r\\n\"" in stream
    assert "normalized_frame = frame.replace" in stream
    assert "self.wfile.write(wire_frame)" in stream
    assert "self.wfile.flush()" in stream
    # Terminal decoration happens only after parsing/ledgering and only when
    # upstream supplied the terminal usage frame.
    post_stream = method[stream_end:]
    assert "elif stream_terminal is not None:" in post_stream
    assert "_attach_response_cost(\n                        stream_terminal" in post_stream
