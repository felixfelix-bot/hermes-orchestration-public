#!/usr/bin/env python3
"""task_classifier_eval.py — offline evaluation for card classifiers (WS5B).

Scores a classifier against a labeled JSONL set (one card per line):
    {"title": "...", "body": "...", "labels": "...", "task_class": "coding"}

Predictors:
  * ``deterministic`` — task_capabilities.classify_task (WS5A fallback)
  * ``http``           — POST {title,body,labels} to a local Laya/Kev sidecar

The report includes accuracy, coverage/abstain, per-class precision/recall/F1,
a confusion matrix, and confidence calibration (mean error + Brier). It is a
shadow tool: it never changes routing.

Usage:
  task_classifier_eval.py --input state/fleet/classifier_eval_sample.jsonl
  task_classifier_eval.py --predictor http --url http://127.0.0.1:8080/classify
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from collections import defaultdict
from pathlib import Path

_HERE = Path(__file__).resolve()
for _p in (_HERE.parents[1] / "engine" / "src",
           Path.home() / ".hermes" / "bot" / "src"):
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))


def load_jsonl(path: str | os.PathLike) -> list[dict]:
    rows = []
    with Path(path).expanduser().open() as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("task_class"):
                rows.append(obj)
    return rows


_BASELINE_RULES = (
    ("schematic_review", ("schematic", "pcb", "kicad", "circuit", "drc")),
    ("plotting", ("plot", "chart", "figure", "graph")),
    ("code_review", ("review", "audit", "diff", "critique")),
    ("math", ("prove", "proof", "derive", "theorem", "equation")),
    ("research", ("research", "compare", "investigate", "survey")),
    ("docs", ("docs", "documentation", "readme", "handover", "notes")),
    ("mechanical", ("bump", "rename", "lint", "chore", "typo")),
    ("coding", ("fix", "bug", "implement", "code", "repo", "test", "build")),
)


def _keyword_baseline(row: dict) -> dict:
    """Small eval-only baseline; WS5A's classifier supersedes it when present."""
    text = " ".join(str(row.get(k) or "") for k in
                    ("title", "body", "labels", "skills")).lower()
    for cls, words in _BASELINE_RULES:
        if any(w in text for w in words):
            return {"task_class": cls, "confidence": 0.6,
                    "classifier": "eval_baseline"}
    return {"task_class": "general", "confidence": 0.3,
            "classifier": "eval_baseline"}


def deterministic_predictor(row: dict) -> dict:
    """Use WS5A's classify_task when present, else the eval baseline."""
    try:
        import task_capabilities as tc  # type: ignore
        fn = getattr(tc, "classify_task", None)
        if callable(fn):
            return fn(row.get("title") or "", row.get("body") or "",
                      row.get("labels") or row.get("skills") or "")
    except Exception:
        pass
    return _keyword_baseline(row)


def http_predictor(url: str, timeout_ms: float = 100.0):
    """Return a predictor that POSTs one card to a local classifier sidecar."""
    timeout = max(0.01, float(timeout_ms) / 1000.0)

    def _predict(row: dict) -> dict:
        body = json.dumps({
            "title": row.get("title") or "",
            "body": row.get("body") or "",
            "labels": row.get("labels") or row.get("skills") or "",
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            obj = json.loads(resp.read().decode("utf-8", "replace"))
        if not isinstance(obj, dict) or not obj.get("task_class"):
            return {}
        return obj
    return _predict


def evaluate(rows: list[dict], predict, min_confidence: float = 0.0) -> dict:
    """Score predictions; low-confidence/empty/raised predictions abstain."""
    confusion: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    labels = sorted({str(r.get("task_class")) for r in rows})
    n = len(rows)
    predicted = correct = covered = correct_covered = errors = 0
    conf_error = brier = 0.0
    for row in rows:
        truth = str(row.get("task_class"))
        try:
            pred = predict(row) or {}
        except Exception:
            errors += 1
            pred = {}
        cls = str(pred.get("task_class") or "")
        try:
            conf = float(pred.get("confidence") or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        if not cls or conf < min_confidence:
            confusion[truth]["__abstain__"] += 1
            continue
        predicted += 1
        confusion[truth][cls] += 1
        hit = cls == truth
        correct += int(hit)
        conf_error += abs(conf - (1.0 if hit else 0.0))
        brier += (conf - (1.0 if hit else 0.0)) ** 2
        if conf >= min_confidence:
            covered += 1
            correct_covered += int(hit)

    per_class = {}
    for c in labels:
        tp = confusion.get(c, {}).get(c, 0)
        fp = sum(confusion.get(other, {}).get(c, 0)
                 for other in labels if other != c)
        fn = sum(v for k, v in confusion.get(c, {}).items()
                 if k not in ("__abstain__", c))
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
        per_class[c] = {
            "precision": round(precision, 4), "recall": round(recall, 4),
            "f1": round(f1, 4), "support": sum(confusion.get(c, {}).values()),
        }
    return {
        "n": n,
        "predicted": predicted,
        "abstain": n - predicted,
        "errors": errors,
        "coverage": round(covered / n, 4) if n else 0.0,
        "accuracy": round(correct / predicted, 4) if predicted else 0.0,
        "accuracy_covered": round(correct_covered / covered, 4) if covered else 0.0,
        "mean_confidence_error": round(conf_error / predicted, 4) if predicted else None,
        "brier": round(brier / predicted, 4) if predicted else None,
        "confusion": {k: dict(v) for k, v in confusion.items()},
        "per_class": per_class,
    }


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Offline card-classifier evaluation")
    ap.add_argument("--input", default="state/fleet/classifier_eval_sample.jsonl")
    ap.add_argument("--predictor", choices=("deterministic", "http"),
                    default="deterministic")
    ap.add_argument("--url", default="")
    ap.add_argument("--timeout-ms", type=float, default=100.0)
    ap.add_argument("--min-confidence", type=float, default=0.0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    rows = load_jsonl(args.input)
    if args.predictor == "http":
        if not args.url:
            ap.error("--predictor http requires --url")
        predict = http_predictor(args.url, args.timeout_ms)
    else:
        predict = deterministic_predictor
    report = evaluate(rows, predict, args.min_confidence)
    report["input"] = args.input
    report["predictor"] = args.predictor
    if args.out:
        Path(args.out).expanduser().write_text(json.dumps(report, indent=1))
    if args.json:
        print(json.dumps(report, indent=1))
    else:
        print(f"n={report['n']} predicted={report['predicted']} "
              f"abstain={report['abstain']} coverage={report['coverage']:.0%} "
              f"accuracy={report['accuracy']:.1%} "
              f"acc@covered={report['accuracy_covered']:.1%}")
        print(f"mean_conf_error={report['mean_confidence_error']} "
              f"brier={report['brier']}")
        for cls, m in sorted(report["per_class"].items()):
            print(f"  {cls}: P={m['precision']:.2f} R={m['recall']:.2f} "
                  f"F1={m['f1']:.2f} n={m['support']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
