#!/usr/bin/env python3
"""jev_e1_replay.py — E1: replay garbage-labeled rows through a System One
endpoint and measure agreement + calibration in OUR domain.

E1 is the cheap ($0, offline-capable, no key) gate before wiring Jev anywhere:
if a typed Noul cannot reproduce the deterministic garbage labels we already
have, Jev adds nothing and we stop. Advisory measurement only.

Usage:
  jev_e1_replay.py --rows rows.jsonl --base-url http://127.0.0.1:8765
  jev_e1_replay.py --rows rows.jsonl --dry-run        # stub backend, plumbing only

rows.jsonl: one JSON object per line with ``text`` and ``label`` (1 = garbage).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from systemone import SystemOneClient, Noul, noul_prob  # noqa: E402

DEFAULT_QUESTION = "Is this model output garbage (empty, malformed, or non-terminating)?"


def brier(preds: list[float], labels: list[int]) -> float:
    n = len(preds)
    return sum((p - y) ** 2 for p, y in zip(preds, labels)) / n if n else 0.0


def agreement(preds: list[float], labels: list[int], threshold: float = 0.5) -> float:
    n = len(preds)
    if not n:
        return 0.0
    return sum(1 for p, y in zip(preds, labels) if int(p >= threshold) == y) / n


def ece(preds: list[float], labels: list[int], bins: int = 10) -> float:
    """Expected calibration error over fixed probability bins."""
    n = len(preds)
    if not n:
        return 0.0
    total = 0.0
    for b in range(bins):
        lo, hi = b / bins, (b + 1) / bins
        idx = [i for i, p in enumerate(preds) if lo <= p < hi or (b == bins - 1 and p == 1.0)]
        if not idx:
            continue
        conf = sum(preds[i] for i in idx) / len(idx)
        acc = sum(labels[i] for i in idx) / len(idx)
        total += (len(idx) / n) * abs(conf - acc)
    return total


def stub_client() -> SystemOneClient:
    """Backend that abstains at 0.5 — proves the plumbing without a model."""
    def transport(url, headers, body):
        qs = body.get("questions", {})
        return {"choices": {k: {"probability": 0.5} for k in qs}}
    return SystemOneClient("http://stub", transport=transport)


def load_rows(path: str, limit: int) -> list[tuple[str, int]]:
    rows = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            d = json.loads(line)
            rows.append((str(d.get("text", ""))[:4000], int(d.get("label", 0))))
            if len(rows) >= limit:
                break
    return rows


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rows", help="JSONL with {text,label}")
    ap.add_argument("--base-url", default="http://127.0.0.1:8765")
    ap.add_argument("--api-key", default="")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--question", default=DEFAULT_QUESTION)
    ap.add_argument("--dry-run", action="store_true", help="use the stub backend")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if not args.rows:
        print("E1: no --rows source yet (garbage-labeled rows). Harness ready.", file=sys.stderr)
        return 2
    rows = load_rows(args.rows, args.limit)
    client = stub_client() if args.dry_run else SystemOneClient(args.base_url, args.api_key)

    preds, labels = [], []
    for text, label in rows:
        res = client.decide(text, {"garbage": Noul(args.question)})
        p = noul_prob(res, "garbage")
        if p is None:
            continue
        preds.append(p)
        labels.append(label)

    report = {"n": len(preds), "agreement": agreement(preds, labels),
              "brier": brier(preds, labels), "ece": ece(preds, labels)}
    if args.json:
        print(json.dumps(report))
    else:
        print(f"E1 replay: n={report['n']}  agreement={report['agreement']*100:.1f}%  "
              f"Brier={report['brier']:.3f}  ECE={report['ece']:.3f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
