#!/usr/bin/env python3
"""model_lane_canary — head-to-head capability probe for two router models.

The fleet's benchmark rows require provenance, and the 1017 snapshot must be
measured independently rather than inheriting the base V4.1 Flash row. This
script sends the SAME small probes to each model through the live proxy and
records correctness, latency, token usage and (when the response exposes it)
cache reads.

Usage:
  python3 scripts/fleet/model_lane_canary.py \
      --base-url http://127.0.0.1:9099/v1 \
      --models deepseek/deepseek-v4.1-flash deepseek/deepseek-v4.1-flash-1017 \
      --out ~/reports/canary/model-lane-1017-$(date -u +%Y%m%dT%H%M%SZ).json

The script never mutates routing. It is safe to run against a staged model:
blocked models simply record ok=false with the router's error string.
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PROBES = (
    {
        "name": "math",
        "prompt": "What is 17 * 23? Reply with the number only, no words.",
        "check": lambda text: "391" in text,
        "max_tokens": 256,
    },
    {
        "name": "data",
        "prompt": ("The values are 3, 5, 8, 13. What is the median? "
                   "Reply with the number only, no words."),
        "check": lambda text: "6.5" in text,
        "max_tokens": 256,
    },
    {
        "name": "coding",
        "prompt": ("Write a Python function add(a, b) that returns a + b. "
                   "Reply with code only, no prose."),
        "check": lambda text: "def add" in text and "return" in text,
        "max_tokens": 512,
    },
    {
        "name": "instruction",
        "prompt": ("Reply with exactly this JSON and nothing else: "
                   '{"ok": true}'),
        "check": lambda text: '"ok"' in text and "true" in text.lower(),
        "max_tokens": 256,
    },
)


def _call(base_url: str, model: str, prompt: str, max_tokens: int,
          timeout: float) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": False,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.load(r)
        latency_ms = int((time.time() - started) * 1000)
        choice = (payload.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        text = str(message.get("content")
                   or message.get("reasoning")
                   or message.get("reasoning_content") or "")
        usage = payload.get("usage") or {}
        return {
            "ok": True,
            "latency_ms": latency_ms,
            "text": text[:500],
            "response_model": payload.get("model"),
            "cost_usd": usage.get("cost"),
            "usage": usage,
        }
    except urllib.error.HTTPError as e:
        return {
            "ok": False,
            "latency_ms": int((time.time() - started) * 1000),
            "error": f"HTTP {e.code}: {e.read().decode(errors='replace')[:400]}",
        }
    except Exception as e:  # pragma: no cover - network/timeout
        return {
            "ok": False,
            "latency_ms": int((time.time() - started) * 1000),
            "error": f"{type(e).__name__}: {e}",
        }


PARALLEL_TOOLS = [
    {"type": "function", "function": {
        "name": "get_weather", "description": "weather for a city",
        "parameters": {"type": "object",
                       "properties": {"city": {"type": "string"}},
                       "required": ["city"]}}},
    {"type": "function", "function": {
        "name": "get_time", "description": "local time for a city",
        "parameters": {"type": "object",
                       "properties": {"city": {"type": "string"}},
                       "required": ["city"]}}},
]


def _call_parallel_tools(base_url: str, model: str, timeout: float) -> dict:
    """Ask the model to emit both tool calls in one assistant turn."""
    body = {
        "model": model,
        "messages": [{"role": "user", "content": (
            "Call BOTH tools in parallel for Paris: get_weather(city=Paris) and "
            "get_time(city=Paris). Do not choose only one.")}],
        "tools": PARALLEL_TOOLS,
        "tool_choice": "auto",
        "max_tokens": 256,
        "temperature": 0,
        "stream": False,
    }
    req = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.load(r)
        choice = (payload.get("choices") or [{}])[0]
        calls = (choice.get("message") or {}).get("tool_calls") or []
        names = [str((c.get("function") or {}).get("name") or "") for c in calls]
        return {
            "ok": True,
            "latency_ms": int((time.time() - started) * 1000),
            "response_model": payload.get("model"),
            "tool_call_count": len(calls),
            "tool_call_names": names,
            "parallel": len(calls) >= 2 and {"get_weather", "get_time"} <= set(names),
        }
    except urllib.error.HTTPError as e:
        return {"ok": False, "parallel": False,
                "error": f"HTTP {e.code}: {e.read().decode(errors='replace')[:400]}"}
    except Exception as e:  # pragma: no cover
        return {"ok": False, "parallel": False,
                "error": f"{type(e).__name__}: {e}"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:9099/v1")
    ap.add_argument("--models", nargs="+", required=True)
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--out", default="")
    ap.add_argument("--parallel-tools", action="store_true",
                    help="also verify two tool calls are emitted in one assistant turn")
    args = ap.parse_args()

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "base_url": args.base_url,
        "probes": [p["name"] for p in PROBES],
        "models": {},
    }
    for model in args.models:
        rows = []
        for probe in PROBES:
            res = _call(args.base_url, model, probe["prompt"],
                        probe["max_tokens"], args.timeout)
            if res.get("ok"):
                res["correct"] = bool(probe["check"](res.get("text", "")))
            else:
                res["correct"] = False
            res["probe"] = probe["name"]
            rows.append(res)
        report["models"][model] = {
            "passed": sum(1 for r in rows if r["correct"]),
            "total": len(rows),
            "results": rows,
        }
        if args.parallel_tools:
            report["models"][model]["parallel_tools"] = _call_parallel_tools(
                args.base_url, model, args.timeout)

    text = json.dumps(report, indent=2)
    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n")
        print(f"wrote {out}")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
