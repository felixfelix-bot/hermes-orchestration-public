"""Protocol-safe final cost decoration for completed OpenAI-compatible bodies."""
from __future__ import annotations

import json
import math
from typing import Optional


def attach_cost(body: bytes, cost_usd: Optional[float], cost_source: Optional[str] = None,
                *, stream: bool = False) -> bytes:
    """Attach final cost only to an existing completed JSON/SSE usage payload.

    This is intentionally a no-op until an upstream response has been fully
    consumed and its final cost recorded. It never fabricates a terminal event.
    """
    if (isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float))
            or not math.isfinite(cost_usd) or cost_usd < 0):
        return body
    # Keep provenance extensible for existing rate-derived provider labels while
    # refusing arbitrary response metadata.
    source = (cost_source if isinstance(cost_source, str) and
              (cost_source in {"measured", "estimated", "flat_rate"} or
               cost_source.startswith("rate_derived")) else None)
    if stream:
        # SSE permits CRLF as well as LF. Preserve the stream's framing style
        # while changing only an existing terminal usage frame.
        separator = b"\r\n\r\n" if b"\r\n\r\n" in body else b"\n\n"
        frames = body.split(separator)
        target = None
        parsed: dict[int, tuple[dict, bytes]] = {}
        for i, frame in enumerate(frames):
            normalized = frame.replace(b"\r\n", b"\n")
            if not normalized.startswith(b"data: "):
                continue
            raw = normalized[6:]
            try:
                doc = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(doc, dict) and isinstance(doc.get("usage"), dict):
                target = i
                parsed[i] = (doc, raw)
        if target is None:
            return body
        doc, _ = parsed[target]
        if "cost" in doc["usage"]:
            return body
        doc["usage"]["cost"] = cost_usd
        if source:
            doc["usage"]["hermes_cost_source"] = source
        frames[target] = b"data: " + json.dumps(doc, separators=(",", ":")).encode()
        return separator.join(frames)
    try:
        doc = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body
    if not isinstance(doc, dict):
        return body
    usage = doc.get("usage")
    if not isinstance(usage, dict):
        usage = doc["usage"] = {}
    if "cost" in usage:
        return body
    usage["cost"] = cost_usd
    if source:
        usage["hermes_cost_source"] = source
    return json.dumps(doc, separators=(",", ":")).encode()
