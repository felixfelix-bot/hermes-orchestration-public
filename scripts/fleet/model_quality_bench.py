#!/usr/bin/env python3
"""model_quality_bench — small, deterministic per-axis probes for the fleet.

Runs the same probes through the live proxy for each requested model and writes
raw correctness/usage/response-model data. It never edits the benchmark registry:
a human/CI promotes levels only after reviewing the results (the registry's
provenance rule).

Usage:
  python3 scripts/fleet/model_quality_bench.py \
      --models deepseek/deepseek-v4.1-flash-1017 deepseek/deepseek-flash \
      --out state/fleet/model_quality_results.json
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PROBES = {
    "math": [
        ("What is 17 * 23? Reply with the number only.", lambda t: "391" in t),
        ("What is 144 / 12? Reply with the number only.", lambda t: "12" in t),
        ("What is 2 ** 10? Reply with the number only.", lambda t: "1024" in t),
    ],
    "data": [
        ("The values are 3, 5, 8, 13. What is the median? Reply with the number only.",
         lambda t: "6.5" in t),
        ("The values are 2, 4, 4, 7, 9. What is the mean? Reply with the number only.",
         lambda t: "5.2" in t),
        ("A CSV has rows (a,1),(b,2),(c,3). What is the sum of the second column? "
         "Reply with the number only.", lambda t: "6" in t),
    ],
    "coding": [
        ("Write a Python function add(a, b) that returns a + b. Reply with code only.",
         lambda t: "def add" in t and "return" in t),
        ("Fix this Python function so it returns the sum: "
         "def add(a,b): return a - b. Reply with code only.",
         lambda t: "def add" in t and ("a + b" in t or "a+b" in t)),
        ("Write a Python function reverse(s) that returns the reversed string. "
         "Reply with code only.",
         lambda t: "def reverse" in t and "return" in t
         and ("[::-1]" in t or "reversed" in t or "s[::-1]" in t)),
    ],
    "reasoning": [
        ("A bat and a ball cost $1.10 total. The bat costs $1.00 more than the ball. "
         "How much does the ball cost? Reply with the dollar amount only.",
         lambda t: "0.05" in t or ".05" in t or "5 cents" in t.lower()),
        ("If all Bloops are Razzies and all Razzies are Lazzies, are all Bloops "
         "Lazzies? Reply yes or no.", lambda t: "yes" in t.lower()),
        ("What comes next in the sequence 2, 6, 12, 20, 30? Reply with the number only.",
         lambda t: "42" in t),
    ],
    "code_review": [
        ("Review this Python: for i in range(len(xs)-1): print(xs[i]). "
         "What is the bug? One sentence.",
         lambda t: any(k in t.lower() for k in ("last", "off-by-one", "misses", "skips"))),
        ("Review this Python: query = 'SELECT * FROM users WHERE name = ' + name. "
         "What is the bug? One sentence.",
         lambda t: any(k in t.lower() for k in ("injection", "parameter", "unsafe", "escape"))),
        ("Review this Python: try: risky()\\nexcept: pass. What is the bug? One sentence.",
         lambda t: any(k in t.lower() for k in ("bare except", "swallow", "hides", "silenc"))),
    ],
    "mechanical": [
        ("Rename the variable `tmp` to `result` in this code: "
         "tmp = 1; print(tmp). Reply with code only.",
         lambda t: "result" in t and "tmp" not in t),
        ("Remove the unused import `os` from: import os\\nimport sys\\nprint(sys.version). "
         "Reply with code only.", lambda t: "import sys" in t and "import os" not in t),
    ],
    "tool_use": [
        ('Reply with exactly this JSON and nothing else: {"ok": true}',
         lambda t: '"ok"' in t and "true" in t.lower()),
        ("Reply with a JSON object with keys status and count: status=ok, count=3.",
         lambda t: _json_ok(t, {"status": "ok", "count": 3})),
        ('Call the tool add with a=2, b=3. Reply with JSON {"tool":"add","a":2,"b":3} '
         "and nothing else.", lambda t: _json_ok(t, {"tool": "add", "a": 2, "b": 3})),
    ],
}


HARD_PROBES = {
    "math": [
        ("How many positive integers n < 1000 are divisible by 3 or 5? "
         "Reply with the number only.", lambda t: "466" in t),
        ("Solve for x: 3^(x+1) = 81. Reply with the number only.",
         lambda t: any(k in t for k in ("x = 3", "x=3", "\n3", " 3")) and "3" in t),
        ("What is the sum of the digits of 2^100? Reply with the number only.",
         lambda t: "115" in t),
    ],
    "data": [
        ("Rows (dept, amount): (a,10),(b,20),(a,30),(b,40),(c,50). "
         "What is the average amount for dept a? Reply with the number only.",
         lambda t: "20" in t),
        ("A table has 10 rows; 3 have NULL in col x. What is the count of "
         "non-null x? Reply with the number only.", lambda t: "7" in t),
        ("Rows (id,score): (1,5),(2,7),(3,7),(4,9). What is the id of the "
         "highest score (lowest id on ties)? Reply with the number only.",
         lambda t: "4" in t),
    ],
    "coding": [
        ("Write a Python function merge_intervals(intervals) that merges "
         "overlapping intervals. Reply with code only.",
         lambda t: "def merge_intervals" in t and "sort" in t
         and ("append" in t or "extend" in t)),
        ("Fix this function so it preserves order: "
         "def dedupe(xs): return list(set(xs)). Reply with code only.",
         lambda t: "def dedupe" in t
         and ("dict.fromkeys" in t or "seen" in t)),
        ("Write a Python function is_balanced(s) for (), [], {}. "
         "Reply with code only.",
         lambda t: "def is_balanced" in t and "stack" in t and "pop" in t),
    ],
    "reasoning": [
        ("If it takes 5 machines 5 minutes to make 5 widgets, how long would "
         "100 machines take to make 100 widgets? Reply with the number of "
         "minutes only.", lambda t: "5" in t),
        ("A farmer has 17 sheep; all but 9 die. How many are left? "
         "Reply with the number only.", lambda t: "9" in t),
        ("A is older than B. B is older than C. D is younger than C. "
         "Who is oldest? Reply with the letter only.",
         lambda t: "A" in t and not t.strip().lower().startswith("b")),
    ],
    "code_review": [
        ("Review: def f(x, cache={}): cache[x]=x; return cache. "
         "What is the bug? One sentence.",
         lambda t: any(k in t.lower() for k in ("mutable", "shared", "default"))),
        ("Review: if not os.path.exists(path): open(path,'w').close(). "
         "What is the bug? One sentence.",
         lambda t: any(k in t.lower() for k in ("race", "toctou", "atomic", "lock"))),
        ("Review: for i in range(len(xs)): if xs[i] == target: return i; i += 1. "
         "What is the bug? One sentence.",
         lambda t: any(k in t.lower() for k in ("no effect", "for loop", "already", "redundant"))),
    ],
    "mechanical": [
        ("Rename the variable `tmp` to `result` in this code: "
         "tmp = 1; print(tmp). Reply with code only.",
         lambda t: "result" in t and "tmp" not in t),
        ("Remove the unused import `os` from: import os\\nimport sys\\nprint(sys.version). "
         "Reply with code only.", lambda t: "import sys" in t and "import os" not in t),
    ],
    "tool_use": [
        ('Reply with exactly this JSON: {"tool":"add","args":{"a":2,"b":3},"ok":true}',
         lambda t: _json_ok(t, {"tool": "add", "ok": True})
         and '"a": 2' in t.replace('"a":2', '"a": 2') or '"a":2' in t),
        ("Reply with JSON keys status=ok, count=3, nested={a:1,b:2}.",
         lambda t: _json_ok(t, {"status": "ok", "count": 3})),
        ('Call add with a=2,b=3. Reply with JSON {"tool":"add","a":2,"b":3}.',
         lambda t: _json_ok(t, {"tool": "add", "a": 2, "b": 3})),
    ],
}

# Accepted response_model values for each requested id (fallbacks are NOT
# accepted: a substituted model must not earn a score).
ALIASES = {
    "deepseek/deepseek-v4.1-flash-1017": {
        "deepseek/deepseek-v4.1-flash-1017",
        "deepseek-v4.1-flash-1017",
        "deepseek-v4.1-flash:1017-cloud",
    },
    "deepseek/deepseek-v4.1-flash-1214": {
        "deepseek/deepseek-v4.1-flash-1214",
        "deepseek-v4.1-flash-1214",
        "deepseek-v4.1-flash:1214-cloud",
        # DeepSeek direct exposes only the vendor alias deepseek-flash; its
        # changelog (2026-12-14) says that alias now serves the 1214 checkpoint.
        "deepseek-flash",
    },
    "deepseek-v4.1-flash:1017-cloud": {"deepseek-v4.1-flash:1017-cloud"},
    "deepseek-v4.1-flash:1214-cloud": {"deepseek-v4.1-flash:1214-cloud"},
    "deepseek/deepseek-flash": {"deepseek/deepseek-flash", "deepseek-v4.1-flash",
                                "deepseek-flash"},
    "gpt-5.6-terra": {"gpt-5.6-terra"},
    "gpt-5.5": {"gpt-5.5"},
    "kimi-k3.1": {"kimi-k3.1", "moonshotai/kimi-k3.1-pro", "kimi-k3.1-pro"},
    "glm-5.3": {"glm-5.3", "z-ai/glm-5.3"},
    "glm-5.3-flash": {"glm-5.3-flash", "z-ai/glm-5.3-flash"},
    "tencent/hy4-preview": {"tencent/hy4-preview"},
    "gpt-6-astra": {"gpt-6-astra"},
}

LEVEL_FOR = {
    "math": ("none", "basic", "strong"),
    "data": ("none", "basic", "strong"),
    "coding": ("economy", "solid", "pro"),
    "reasoning": ("basic", "solid", "deep"),
    "code_review": ("basic", "solid", "deep"),
    "mechanical": ("economy", "solid", "pro"),
    "tool_use": ("ok", "good", "strong"),
}


def _json_ok(text: str, want: dict) -> bool:
    import re
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return False
    try:
        got = json.loads(m.group(0))
    except Exception:
        return False
    return all(got.get(k) == v for k, v in want.items())


def _call(base: str, model: str, prompt: str, max_tokens: int,
          timeout: float, api_key: str = "") -> dict:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "stream": False}
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(
        base.rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers=headers)
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.load(r)
        msg = ((payload.get("choices") or [{}])[0].get("message") or {})
        text = str(msg.get("content") or msg.get("reasoning")
                   or msg.get("reasoning_content") or "")
        usage = payload.get("usage") or {}
        return {"ok": True, "text": text[:800],
                "response_model": payload.get("model"),
                "cost_usd": usage.get("cost"),
                "usage": usage,
                "latency_ms": int((time.time() - started) * 1000)}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}",
                "latency_ms": int((time.time() - started) * 1000)}
    except Exception as e:  # pragma: no cover
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "latency_ms": int((time.time() - started) * 1000)}


def _level(axis: str, passed: int, total: int) -> str:
    levels = LEVEL_FOR.get(axis)
    if not levels:
        return "none"
    if passed >= total:
        return levels[2]
    if passed >= max(1, total - 1):
        return levels[1]
    return levels[0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:9099/v1")
    ap.add_argument("--models", nargs="+", required=True)
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--out", default="")
    ap.add_argument("--hard", action="store_true",
                    help="use the harder differentiation suite")
    ap.add_argument("--api-key-env", default="",
                    help="optional env var name whose value is sent as a Bearer token "
                         "(e.g. OLLAMA_CLOUD_API_KEY for a direct lane canary)")
    args = ap.parse_args()
    api_key = os.environ.get(args.api_key_env, "") if args.api_key_env else ""

    report = {"generated_at": datetime.now(timezone.utc).isoformat(),
              "base_url": args.base_url, "suite": "hard" if args.hard else "easy",
              "models": {}}
    for model in args.models:
        accepted = ALIASES.get(model, {model})
        rows = {}
        probes_cfg = HARD_PROBES if args.hard else PROBES
        for axis, probes in probes_cfg.items():
            results = []
            for prompt, check in probes:
                res = _call(args.base_url, model, prompt, 384, args.timeout,
                            api_key=api_key)
                if res.get("ok"):
                    served = str(res.get("response_model") or "")
                    res["substituted"] = bool(accepted and served not in accepted)
                    res["correct"] = (not res["substituted"]) and bool(check(res.get("text", "")))
                else:
                    res["correct"] = False
                    res["substituted"] = False
                results.append(res)
            passed = sum(1 for r in results if r.get("correct"))
            served_ok = [r for r in results if r.get("ok") and not r.get("substituted")]
            rows[axis] = {
                "passed": passed,
                "total": len(probes),
                "level": _level(axis, passed, len(probes)),
                "served_as": sorted({r.get("response_model") for r in served_ok
                                     if r.get("response_model")}),
                "results": results,
            }
        report["models"][model] = rows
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
