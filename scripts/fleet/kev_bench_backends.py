#!/usr/bin/env python3
"""Benchmark Kev decision backends on the real Hermes decision corpus.

Reads state/fleet/kev_decision_corpus.jsonl and compares:
  deterministic, ollama_cloud, deepseek, openrouter, kev_local, poorjev.

Writes state/fleet/kev_backend_bench.json and a markdown summary. Read-only:
it never applies a model to a card.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
CORPUS = HERMES / "state" / "fleet" / "kev_decision_corpus.jsonl"
OUT = HERMES / "state" / "fleet" / "kev_backend_bench.json"
MD = HERMES / "state" / "fleet" / "kev_backend_bench.md"

sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "engine" / "src"))

import kev_backends as kb  # noqa: E402


def _pct(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


def _pctile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * p))))
    return round(s[idx], 1)


def _choice(resp: dict | None) -> str:
    return str(((resp or {}).get("answers") or {}).get("best_model", {})
               .get("choice") or "")


def run_backend(name: str, rows: list[dict], cfg: dict) -> dict:
    lat: list[float] = []
    valid = ineligible = 0
    agree_hist = agree_det = 0
    tokens = 0
    outcomes: dict[str, Counter] = defaultdict(Counter)
    samples = []
    for r in rows:
        cands = r.get("candidates") or []
        eligible = [str(c.get("model")) for c in cands]
        det = kb.deterministic_answers(cands, r.get("band_info"))
        det_choice = _choice(det)
        started = time.time()
        if name == "deterministic":
            resp = det
        else:
            resp = kb.call_backend(name, r.get("state") or {},
                                   r.get("questions") or {}, cfg,
                                   cands, r.get("band_info"))
        elapsed = int((time.time() - started) * 1000)
        lat.append(elapsed)
        chosen = _choice(resp)
        ok = bool(chosen) and chosen in set(eligible)
        if ok:
            valid += 1
        elif chosen:
            ineligible += 1
        if chosen and chosen == r.get("historical_chosen"):
            agree_hist += 1
        if chosen and chosen == det_choice:
            agree_det += 1
        usage = (resp or {}).get("usage") or {}
        tokens += int(usage.get("total_tokens") or 0)
        status = str(r.get("task_status") or "unknown")
        outcomes[chosen or "(none)"][status] += 1
        samples.append({"board": r.get("board"), "task_id": r.get("task_id"),
                        "band": r.get("band"), "chosen": chosen or None,
                        "historical": r.get("historical_chosen"),
                        "deterministic": det_choice or None,
                        "valid": ok, "latency_ms": elapsed,
                        "source": (resp or {}).get("_source")})
    n = len(rows)
    return {
        "backend": name,
        "rows": n,
        "valid": valid,
        "valid_rate": _pct(valid, n),
        "ineligible": ineligible,
        "ineligible_rate": _pct(ineligible, n),
        "agreement_historical": _pct(agree_hist, n),
        "agreement_deterministic": _pct(agree_det, n),
        "latency_p50_ms": _pctile(lat, 0.50),
        "latency_p95_ms": _pctile(lat, 0.95),
        "latency_max_ms": max(lat) if lat else None,
        "tokens": tokens,
        "samples": samples,
        "outcomes": {k: dict(v) for k, v in outcomes.items()},
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default=str(CORPUS))
    ap.add_argument("--backends",
                    default="deterministic,ollama_cloud,deepseek,openrouter")
    ap.add_argument("--limit", type=int, default=20,
                    help="0 = all corpus rows")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    path = Path(args.corpus)
    if not path.exists():
        print(json.dumps({"error": "corpus missing", "path": str(path)}))
        return 1
    rows = [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]
    if args.limit:
        rows = rows[:args.limit]
    cfg = kb.load_config()
    cfg = dict(cfg, no_cache=True)
    names = [n.strip() for n in args.backends.split(",") if n.strip()]
    results = [run_backend(name, rows, cfg) for name in names]
    payload = {"generated_at": time.time(), "corpus": str(path),
               "rows": len(rows), "results": results}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, indent=1, default=str))

    lines = ["# Kev backend benchmark", "",
             f"- Corpus: `{path}`",
             f"- Rows: **{len(rows)}**",
             f"- Generated: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
             "", "| Backend | Valid | In eligible | Agree Kev | Agree det | p50 | p95 | Tokens |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for r in results:
        lines.append(
            f"| {r['backend']} | {r['valid_rate']} | "
            f"{None if r['ineligible_rate'] is None else 1 - r['ineligible_rate']} | "
            f"{r['agreement_historical']} | {r['agreement_deterministic']} | "
            f"{r['latency_p50_ms']}ms | {r['latency_p95_ms']}ms | {r['tokens']} |")
    lines += ["", "## Notes", "",
              "- `valid` = a choice was returned and it is in the eligible set.",
              "- `agree det` = agreement with the deterministic policy.",
              "- `agree Kev` = agreement with the historical Kev-4B choice.",
              "- This is a routing-decision benchmark, not a task-quality eval; "
              "pair it with outcome joins before changing the default."]
    MD.write_text("\n".join(lines) + "\n")
    print(json.dumps(payload, indent=1, default=str) if args.json
          else f"wrote {OUT} and {MD}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
