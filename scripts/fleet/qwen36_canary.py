#!/usr/bin/env python3
"""Live canary for qwen3.6-35b via the flat router (127.0.0.1:9099).

T1: tiny completion (max_tokens=8) — liveness + served model.
T2: review-shaped call (max_tokens=20000) — does a VERDICT: line come back?
"""
import json
import time
import urllib.request
import urllib.error
import sys

PROXY = "http://127.0.0.1:9099"

REVIEW_PROMPT = """You are a cross-family code reviewer. Review the following diff and respond with a verdict.

=== DIFF ===
--- a/scripts/example.py
+++ b/scripts/example.py
@@ -10,7 +10,7 @@ def process(items):
-    total = 0
-    for i in items:
-        total += i
-    return total
+    total = sum(items)
+    return total
=== END DIFF ===

Respond in this exact format:
SUMMARY: <one line>
FINDINGS: <numbered list or 'none'>
VERDICT: APPROVED | REJECTED"""


def call(model, prompt, max_tokens, label):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "stream": False,
    }
    req = urllib.request.Request(
        PROXY + "/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            body = json.loads(r.read())
            status = r.status
    except urllib.error.HTTPError as e:
        elapsed = time.time() - t0
        err_body = e.read().decode(errors="replace")[:2000]
        print(f"[{label}] HTTP {e.code} after {elapsed:.0f} ms")
        print(f"[{label}] body: {err_body}")
        return None
    elapsed_ms = (time.time() - t0) * 1000
    choice = (body.get("choices") or [{}])[0]
    content = choice.get("message", {}).get("content") or ""
    finish = choice.get("finish_reason")
    usage = body.get("usage") or {}
    out_tokens = usage.get("completion_tokens")
    served = body.get("model") or choice.get("model") or "?"
    has_verdict = "VERDICT:" in content
    print(f"[{label}] HTTP {status} latency={elapsed_ms:.0f}ms served={served} "
          f"out_tokens={out_tokens} finish={finish} VERDICT_line={has_verdict}")
    print(f"[{label}] content ({len(content)} chars): {content[:600]!r}")
    return body


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "both"
    if which in ("tiny", "both"):
        call("qwen3.6-35b", "Reply with exactly: OK", 8, "T1-tiny")
    if which in ("review", "both"):
        call("qwen3.6-35b", REVIEW_PROMPT, 20000, "T2-review")