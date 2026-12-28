#!/usr/bin/env python3
"""batch_queue.py — background jobs on the OpenRouter Batch API.

Directory queue (no daemon):
  ~/.hermes/bot/batch_queue/pending|running|done|failed/<job>.json

A job is a small JSON document:
  {"id","model","requests","kind","created_at","batch_id","status"}

`--once` submits pending jobs, polls running ones, and moves final results to
done/ or failed/. A systemd timer runs it every 5 minutes. It never touches the
sync router; `:batch` models are selected inside openrouter_batch.py.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import openrouter_batch as ob  # type: ignore

QUEUE = Path(os.environ.get("HERMES_BATCH_QUEUE",
                            str(Path.home() / ".hermes" / "bot" / "batch_queue")))
FINAL = {"completed", "failed", "expired", "cancelled"}


def dirs(root: Path | None = None) -> dict[str, Path]:
    root = Path(root or QUEUE).expanduser()
    out = {name: root / name for name in ("pending", "running", "done", "failed")}
    for p in out.values():
        p.mkdir(parents=True, exist_ok=True)
    return out


def _write(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str))
    tmp.replace(path)


def _read(path: Path) -> dict | None:
    try:
        obj = json.loads(path.read_text())
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def enqueue(requests: list[dict], *, model: str | None = None,
            kind: str = "background", max_tokens: int | None = None,
            root: Path | None = None, meta: dict | None = None) -> str:
    d = dirs(root)
    job_id = "bq-" + time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
    chosen = model or ob.choose_model(kind, max_tokens)
    job = {
        "id": job_id, "model": ob.normalize_model(chosen),
        "requests": requests, "kind": kind, "created_at": time.time(),
        "batch_id": None, "status": "pending", "attempts": 0,
        "meta": meta or {},
    }
    _write(d["pending"] / f"{job_id}.json", job)
    return job_id


def run_once(*, max_submit: int = 3, root: Path | None = None,
             submit_fn=None, get_fn=None) -> dict:
    d = dirs(root)
    submit = submit_fn or ob.submit
    get = get_fn or ob.get
    stats = {"submitted": 0, "polled": 0, "done": 0, "failed": 0,
             "pending": 0, "running": 0}

    for path in sorted(d["pending"].glob("*.json"))[:max(1, max_submit)]:
        job = _read(path)
        if not job:
            path.replace(d["failed"] / path.name)
            stats["failed"] += 1
            continue
        try:
            body = submit(job.get("model") or ob.DEFAULT_MODEL,
                          job.get("requests") or [])
            job.update(batch_id=body.get("id"), status=body.get("status", "validating"),
                       submitted_at=time.time())
            _write(d["running"] / path.name, job)
            path.unlink()
            stats["submitted"] += 1
        except Exception as exc:  # noqa: BLE001
            job["attempts"] = int(job.get("attempts") or 0) + 1
            job["last_error"] = str(exc)[:800]
            job["status"] = "pending" if job["attempts"] < 3 else "failed"
            target = d["pending"] if job["status"] == "pending" else d["failed"]
            _write(target / path.name, job)
            if job["status"] == "failed":
                path.unlink()
                stats["failed"] += 1

    for path in sorted(d["running"].glob("*.json")):
        job = _read(path)
        if not job or not job.get("batch_id"):
            path.replace(d["failed"] / path.name)
            stats["failed"] += 1
            continue
        try:
            body = get(job["batch_id"])
        except Exception as exc:  # noqa: BLE001
            job["last_error"] = str(exc)[:800]
            job["last_polled"] = time.time()
            _write(path, job)
            continue
        stats["polled"] += 1
        status = str(body.get("status") or "")
        job.update(status=status, last_polled=time.time(),
                   request_counts=body.get("request_counts"),
                   usage=body.get("usage"))
        if status in FINAL:
            job["batch"] = body
            target = d["done"] if status == "completed" else d["failed"]
            _write(target / path.name, job)
            path.unlink()
            stats["done" if status == "completed" else "failed"] += 1
        else:
            _write(path, job)

    stats["pending"] = len(list(d["pending"].glob("*.json")))
    stats["running"] = len(list(d["running"].glob("*.json")))
    return stats


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="OpenRouter batch background queue")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--add", action="store_true")
    ap.add_argument("--input", default=None, help="JSONL requests for --add")
    ap.add_argument("--model", default=None)
    ap.add_argument("--kind", default="background",
                    choices=("background", "output_heavy"))
    ap.add_argument("--max-tokens", type=int, default=None)
    ap.add_argument("--meta", default=None, help="JSON metadata for --add")
    ap.add_argument("--max-submit", type=int, default=3)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.add:
        if not args.input:
            ap.error("--add requires --input")
        job_id = enqueue(ob.load_requests(args.input), model=args.model,
                         kind=args.kind, max_tokens=args.max_tokens,
                         meta=(json.loads(args.meta) if args.meta else None))
        print(job_id)
        return 0
    stats = run_once(max_submit=args.max_submit)
    print(json.dumps(stats, indent=1) if args.json else
          " ".join(f"{k}={v}" for k, v in stats.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
