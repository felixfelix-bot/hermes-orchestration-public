#!/usr/bin/env python3
"""openai_vs_deepseek_eval — measure the OpenAI general workhorse vs DeepSeek
V4.1 Flash on OUR tasks, while the OpenAI lane is default-on (2026-10-08).

The canonical benchmark registry marks the OpenAI slugs as floor-meeting
placeholders, so general routing to them is enabled (operator directive) BUT must
be measured. This runner probes the live router and records, per (model, probe):
non-empty rate, latency, and (when exposed) $/M — writing evidence rows that a
review promotes into state/fleet/model_benchmarks.yaml.

Bounded and idempotent: --max-calls + --deadline caps, a machine-readable result,
no silent retry. Never writes the canonical registry directly.

Usage:
    python3 scripts/eval/openai_vs_deepseek_eval.py --dry-run
    python3 scripts/eval/openai_vs_deepseek_eval.py --router http://127.0.0.1:9099 \
        --out /tmp/eval.jsonl --max-calls 40
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_ROUTER = os.environ.get("HERMES_ROUTER_URL", "http://127.0.0.1:9099")

CANDIDATES = [
    "gpt-6-astra",
    "gpt-5.5",
    "gpt-5.6-sol",
    "deepseek/deepseek-flash",
    "deepseek/deepseek-v4-pro",
]

# Small, discriminating probes. Spatial probe uses a layout question the fleet
# actually cares about; the E1-style probe checks completion quality.
PROBES = [
    {"id": "spatial-layout",
     "prompt": "Place 6 components on a 40x30 board so no two overlap and the "
               "power trace length is minimised. Give coordinates and a one-line "
               "justification.", "kind": "spatial"},
    {"id": "reason-plane",
     "prompt": "A plane leaves at 09:15 travelling 480 km/h; a second leaves "
               "the same point at 09:45 travelling 560 km/h. When does the "
               "second catch the first? Show the steps.", "kind": "reasoning"},
    {"id": "code-fix",
     "prompt": "This Python returns None for empty input unexpectedly:\n"
               "def f(xs):\n  return min(xs) if xs else None\n"
               "Explain and give a corrected version.", "kind": "coding"},
]


def _post(router: str, model: str, prompt: str, timeout: int = 60) -> dict:
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                       "max_tokens": 400}).encode()
    req = urllib.request.Request(f"{router}/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            status = resp.status
    except urllib.error.HTTPError as e:  # 4xx/5xx — capture code + body
        try:
            err = e.read().decode()[:300]
        except Exception:  # noqa: BLE001
            err = str(e)
        return {"status": e.code, "error": err, "latency_s": time.time() - t0}
    except Exception as e:  # noqa: BLE001
        return {"status": 0, "error": str(e)[:200], "latency_s": time.time() - t0}
    dt = time.time() - t0
    try:
        data = json.loads(raw)
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
    except Exception:
        text = ""
    return {"status": status, "latency_s": dt, "chars": len(text),
            "empty": not text.strip(),
            "model": data.get("model") if isinstance(data, dict) else None}


def _dry_run() -> int:
    print("dry-run plan (no network):")
    print(f"  router: {DEFAULT_ROUTER}")
    for m in CANDIDATES:
        print(f"  candidate: {m}")
    for p in PROBES:
        print(f"  probe: {p['id']} ({p['kind']})")
    print(f"  calls: {len(CANDIDATES) * len(PROBES)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--router", default=DEFAULT_ROUTER)
    ap.add_argument("--out", default="/tmp/openai_vs_deepseek_eval.jsonl")
    ap.add_argument("--max-calls", type=int, default=40)
    ap.add_argument("--deadline", type=int, default=600)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if args.dry_run:
        return _dry_run()

    start = time.time()
    calls = 0
    rows: list[dict] = []
    for model in CANDIDATES:
        for probe in PROBES:
            if calls >= args.max_calls or (time.time() - start) >= args.deadline:
                print(f"budget reached after {calls} calls", file=sys.stderr)
                break
            calls += 1
            r = _post(args.router, model, probe["prompt"])
            r.update({"model_requested": model, "probe": probe["id"], "kind": probe["kind"],
                      "at": datetime.now(timezone.utc).isoformat()})
            rows.append(r)
            print(f"  {model:28s} {probe['id']:16s} status={r.get('status')} "
                  f"empty={r.get('empty')} {r.get('latency_s',0):.2f}s")
        else:
            continue
        break

    with open(args.out, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    # aggregate
    agg: dict[str, dict] = {}
    for r in rows:
        a = agg.setdefault(r["model_requested"], {"n": 0, "ok": 0, "err": 0, "lat": []})
        a["n"] += 1
        if r.get("status") == 200 and not r.get("empty"):
            a["ok"] += 1
        else:
            a["err"] += 1
        if r.get("latency_s"):
            a["lat"].append(r["latency_s"])
    print("\nsummary (promote to model_benchmarks.yaml with evidence:):")
    for m, a in agg.items():
        lat = sorted(a["lat"])
        p50 = lat[len(lat) // 2] if lat else 0.0
        print(f"  {m:28s} ok={a['ok']}/{a['n']} err={a['err']} p50={p50:.2f}s")
    print(f"  result: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
