#!/usr/bin/env python3
"""Behavioral canary: the manager route survives deepseek assistant-turn echo.

Context (2026-10-16, pr/stop-recurring-503): tier/manager-min + tier/worker-heavy
were reordered to lead with a live lane (hermes/workhorse -> deepseek-flash)
instead of the dead glm-5.3. The 2026-10-13 stopgap existed because DeepSeek's
thinking mode returned a NON-RETRYABLE 400 when `reasoning_content` was not
echoed back. That pad shipped (zai_proxy.py). This canary proves the ACTUAL
route: a multi-turn request (assistant turn present) through the flat router is
served BY A DEEPSEEK MODEL (not merely by some other candidate).

Correctness rules (cold review R2):
  - An HTTP 4xx/5xx is a FAILURE, not a skip — report status + body. The whole
    point is to catch the thinking-mode 400; swallowing it would be a green lie.
  - Only a genuine connectivity error skips (pytest.skip).
  - The served model must be deepseek, or the tier could pass via another
    candidate and never exercise the pad.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

import pytest

ROUTER = os.environ.get("FLAT_ROUTER_URL", "http://127.0.0.1:9099")


def _post(model: str, messages: list):
    body = json.dumps({"model": model, "messages": messages, "max_tokens": 16}).encode()
    req = urllib.request.Request(
        f"{ROUTER}/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json", "X-No-Class-Fallback": "1"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode()[:400]
        except Exception:
            pass
        # A reachable router that rejects the request is the failure we hunt.
        pytest.fail(f"router HTTP {e.code} on {model}: {detail}")
    except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
        pytest.skip(f"router unreachable ({e})")
    except Exception as e:  # malformed body etc. must NOT pass
        pytest.fail(f"unexpected error talking to router: {e!r}")


def test_manager_tier_multi_turn_is_served_by_deepseek():
    msgs = [{"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "say bye"}]
    d = _post("tier/manager-min", msgs)
    err = str(d.get("error") or "")
    assert not err, f"manager route returned an error: {err}"
    served = str(d.get("model") or "")
    assert "deepseek" in served.lower(), (
        f"expected a deepseek model (the pad under test), served={served!r} "
        "(a non-deepseek candidate would not exercise the reasoning_content pad)")


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
