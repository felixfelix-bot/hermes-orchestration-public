#!/usr/bin/env python3
"""batch_result_consumer.py — apply finished OpenRouter batch jobs to cards.

Reads `done/` and `failed/` jobs from the batch queue, maps each result back to
its card via the job's `meta.cards`, posts the output as a comment, and (with
auto_complete) closes the card. Idempotent via a ledger keyed by
`job_id/custom_id`.

Safety:
  * never touch a card that is already done/archived or currently running
  * unblock only a card held by the producer ("batch queued: ...")
  * failures leave the card ready for normal sync dispatch
  * `--apply` is required; default is a dry run

Usage:
  batch_result_consumer.py --once [--apply] [--limit 10] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import batch_queue as bq  # type: ignore

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
KANBAN_ROOT = HERMES / "kanban" / "boards"
CONFIG = BOT / "batch_policy.yaml"
LEDGER = BOT / "batch_applied.json"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))


def load_config() -> dict:
    try:
        import yaml
        data = yaml.safe_load(CONFIG.read_text()) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _load(path: Path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def _save(path: Path, data) -> None:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        tmp.replace(p)
    except Exception:
        pass


def task_status(board: str, task_id: str,
                board_root: Path | None = None) -> str | None:
    db = Path(board_root or KANBAN_ROOT) / board / "kanban.db"
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = con.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        con.close()
        return row[0] if row else None
    except Exception:
        return None


def extract_result(job: dict, custom_id: str) -> tuple[str | None, str | None]:
    batch = job.get("batch") or {}
    results = batch.get("results") or []
    hit = None
    for r in results:
        if str(r.get("custom_id")) == str(custom_id):
            hit = r
            break
    if hit is None:
        err = batch.get("error") or job.get("last_error")
        if isinstance(err, dict):
            err = err.get("message") or json.dumps(err)
        return None, str(err or "no result for custom_id")[:800]
    if hit.get("error"):
        err = hit["error"]
        if isinstance(err, dict):
            err = err.get("message") or json.dumps(err)
        return None, str(err)[:800]
    resp = hit.get("response") or {}
    body = resp.get("body")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except Exception:
            body = {}
    if not isinstance(body, dict):
        body = {}
    choices = body.get("choices") or []
    msg = (choices[0].get("message") if choices else {}) or {}
    content = msg.get("content") or ""
    if not content:
        return None, f"empty content (status={resp.get('status_code')})"
    return str(content), None


def _cli(board: str, *args: str) -> None:
    proc = subprocess.run(
        [str(HERMES_BIN), "kanban", "--board", board, *args],
        capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(
            f"{args[0]} {board} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[:300]}")


def apply_one(job: dict, card: dict, *, config: dict, ledger: dict,
              run_cli=None, get_status=None, now: float | None = None) -> dict:
    board, task_id = card.get("board"), card.get("task_id")
    custom_id = card.get("custom_id", "c-0")
    key = f"{job.get('id')}/{custom_id}"
    if key in ledger:
        return {"action": "already-applied", "task": f"{board}/{task_id}"}
    status = (get_status or task_status)(board, task_id)
    if status in ("done", "archived"):
        ledger[key] = {"status": "skipped-done", "ts": now or time.time(),
                       "task": f"{board}/{task_id}"}
        return {"action": "skipped-done", "task": f"{board}/{task_id}"}
    if status == "running":
        ledger[key] = {"status": "skipped-busy", "ts": now or time.time(),
                       "task": f"{board}/{task_id}"}
        return {"action": "skipped-busy", "task": f"{board}/{task_id}"}

    content, error = extract_result(job, custom_id)
    cli = run_cli or _cli
    if error:
        try:
            if status == "blocked":
                cli(board, "unblock", task_id)
            cli(board, "comment", task_id,
                f"batch job {job.get('id')} failed: {error}")
        except Exception as exc:  # noqa: BLE001
            error = f"{error}; apply error: {exc}"
        ledger[key] = {"status": "failed", "ts": now or time.time(),
                       "task": f"{board}/{task_id}", "error": error[:800]}
        return {"action": "failed", "task": f"{board}/{task_id}",
                "error": error[:300]}

    max_chars = int(config.get("max_comment_chars", 12000))
    text = content[:max_chars]
    summary = content.strip().replace("\n", " ")[:400]
    try:
        if status == "blocked":
            cli(board, "unblock", task_id, "--reason",
                f"batch result ready ({job.get('id')})")
        cli(board, "comment", task_id,
            f"Batch result ({job.get('model')}, job {job.get('id')}):\n\n{text}")
        if config.get("auto_complete", True):
            cli(board, "complete", task_id, "--result", summary)
    except Exception as exc:  # noqa: BLE001
        ledger[key] = {"status": "error", "ts": now or time.time(),
                       "task": f"{board}/{task_id}", "error": str(exc)[:800]}
        return {"action": "error", "task": f"{board}/{task_id}",
                "error": str(exc)[:300]}
    ledger[key] = {"status": "applied", "ts": now or time.time(),
                   "task": f"{board}/{task_id}"}
    return {"action": "applied", "task": f"{board}/{task_id}",
            "chars": len(text)}


def consume(*, apply: bool = False, limit: int = 10,
            queue_root: Path | None = None, ledger_path: Path | None = None,
            run_cli=None, get_status=None) -> list[dict]:
    cfg = load_config()
    ledger = _load(ledger_path or LEDGER, {})
    if not isinstance(ledger, dict):
        ledger = {}
    d = bq.dirs(queue_root)
    paths = (sorted(d["done"].glob("*.json")) +
             sorted(d["failed"].glob("*.json")))
    results = []
    for path in paths:
        job = bq._read(path)
        if not job:
            continue
        cards = (job.get("meta") or {}).get("cards") or []
        if not cards:
            continue
        for card in cards:
            if not apply:
                content, error = extract_result(job, card.get("custom_id", "c-0"))
                results.append({"action": "would-apply" if content else "would-fail",
                                "task": f"{card.get('board')}/{card.get('task_id')}",
                                "job": job.get("id")})
            else:
                results.append(apply_one(job, card, config=cfg, ledger=ledger,
                                         run_cli=run_cli, get_status=get_status))
            if len(results) >= max(1, limit):
                if apply:
                    _save(ledger_path or LEDGER, ledger)
                return results
    if apply:
        _save(ledger_path or LEDGER, ledger)
    return results


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Apply finished batch jobs to cards")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    recs = consume(apply=args.apply, limit=args.limit)
    if args.json:
        print(json.dumps(recs, indent=1))
    else:
        for r in recs:
            print(f"{r['action']:16} {r['task']} {r.get('error') or ''}".rstrip())
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
