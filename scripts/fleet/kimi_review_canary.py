#!/usr/bin/env python3
"""Live canary for the kimi review lanes via the flat router (127.0.0.1:9099).

T1: tiny completion (max_tokens=8) — liveness + served model.
T2: review-shaped call (max_tokens=20000) — must return NON-EMPTY content with a
    VERDICT/OVERALL marker. This guards the reasoning-lane empty-content failure
    (content:"" with finish_reason:"length") that produced empty reviews on
    2026-10-06, where the lane spent its whole completion budget on hidden CoT.

Exit: 0 = every lane passed; 1 = at least one lane failed.

Usage:
    kimi_review_canary.py [model ...]
Default models: the tier/review-kimi candidates.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

PROXY = "http://127.0.0.1:9099"
DEFAULT_MODELS = ["kimi-k3", "kimi-k2.7-code", "kimi-k3:cloud"]
REVIEW_BUDGET = 20000
VERDICT_MARKERS = ("VERDICT:", "OVERALL:", "FINDING")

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


def _call(model: str, prompt: str, max_tokens: int) -> dict | None:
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
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"  HTTP {e.code}: {e.read().decode(errors='replace')[:400]}")
        return None
    except Exception as e:  # noqa: BLE001
        print(f"  {type(e).__name__}: {e}")
        return None


def _content(body: dict) -> str:
    msg = ((body.get("choices") or [{}])[0].get("message") or {})
    return (msg.get("content") or "").strip()


def check(model: str) -> bool:
    print(f"== {model} ==")
    t0 = time.time()
    body = _call(model, "Reply with exactly: OK", 8)
    if body is None:
        print(f"  T1 FAIL (no response)\n")
        return False
    served = body.get("model") or "?"
    print(f"  T1 ok served={served} ({time.time() - t0:.0f}ms)")

    t0 = time.time()
    body = _call(model, REVIEW_PROMPT, REVIEW_BUDGET)
    if body is None:
        print("  T2 FAIL (no response)\n")
        return False
    content = _content(body)
    choice = (body.get("choices") or [{}])[0]
    usage = body.get("usage") or {}
    ok = bool(content) and any(m in content for m in VERDICT_MARKERS)
    print(
        f"  T2 {'ok' if ok else 'FAIL'} content={len(content)} chars "
        f"finish={choice.get('finish_reason')} "
        f"out_tokens={usage.get('completion_tokens')} ({time.time() - t0:.0f}ms)"
    )
    if not ok:
        print(f"  content={content[:300]!r}  <- empty/reasoning-only review")
    print()
    return ok


def main(argv: list[str]) -> int:
    models = argv or DEFAULT_MODELS
    results = {m: check(m) for m in models}
    failed = [m for m, ok in results.items() if not ok]
    if failed:
        print(f"CANARY FAIL: {', '.join(failed)}")
        return 1
    print(f"CANARY OK: {', '.join(models)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
