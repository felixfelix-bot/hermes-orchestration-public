#!/usr/bin/env python3
"""batch_producer.py — enqueue answer-only background cards on the Batch API.

Batch is asynchronous (up to 24h) and has **no tools/workspace**, so this
producer only selects cards whose deliverable is a single text response:
docs, research, summaries, extraction. Coding/review/plot/schematic cards stay
on sync dispatch.

Safety:
  * ready cards only, no active children (never block a chain)
  * classifier says batch_eligible and confidence >= threshold
  * operator priority <= max_priority (background/low by default)
  * deny-keyword filter (tracking, gated, do-not-dispatch, needs-input, ...)
  * one in-flight/recent job per (board, task, content-hash)
  * `--apply` is required; the default is a dry run
  * with hold_while_batching, the card is blocked (transient) so a sync worker
    cannot claim it while the batch runs; the consumer unblocks it.

Usage:
  batch_producer.py --once [--apply] [--limit 5] [--board B] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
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
import openrouter_batch as ob  # type: ignore

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
KANBAN_ROOT = HERMES / "kanban" / "boards"
CACHE = BOT / "classifications.db"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
CONFIG = BOT / "batch_policy.yaml"
STATE = BOT / "batch_producer_state.json"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))

DEFAULTS = {
    "enabled": True,
    "allow_classes": ["docs", "research", "general"],
    "deny_keywords": ["tracking", "do not dispatch", "gated", "needs_input",
                      "decision", "placeholder", "superseded", "obsolete"],
    "max_priority": 1,
    "min_confidence": 0.70,
    "max_prompt_chars": 120000,
    "max_tokens": 2048,
    "output_heavy_chars": 60000,
    "max_jobs_per_run": 5,
    "max_jobs_per_day": 50,
    "hold_while_batching": True,
    "retry_after_s": 86400,
    "extra_boards": [],
}
SYSTEM_PROMPT = (
    "You are completing a background kanban card for an engineering team. "
    "Return the final deliverable as plain text in one response. You have no "
    "tools, no repository access, and no ability to ask follow-up questions. "
    "Be accurate and concise; state assumptions explicitly. If the card asks "
    "for code changes or actions you cannot perform, say so and provide the "
    "text deliverable (analysis, plan, review, or documentation) instead."
)


def load_yaml(path: Path) -> dict:
    try:
        import yaml
        data = yaml.safe_load(path.read_text()) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_config(path: Path | None = None) -> dict:
    cfg = dict(DEFAULTS)
    cfg.update(load_yaml(Path(path or CONFIG)))
    return cfg


def dispatch_boards() -> list[str]:
    try:
        return [str(b) for b in (json.loads(POLICY.read_text()).get("boards") or [])]
    except Exception:
        return []


def _load_state(path: Path | None = None) -> dict:
    try:
        data = json.loads(Path(path or STATE).read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict, path: Path | None = None) -> None:
    p = Path(path or STATE)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
        tmp.replace(p)
    except Exception:
        pass


def _hash(title: str, body: str) -> str:
    h = hashlib.sha256()
    h.update((title or "").encode("utf-8", "replace"))
    h.update(b"\0")
    h.update((body or "").encode("utf-8", "replace"))
    return h.hexdigest()


def _active_children(links: dict, status: dict, task_id: str) -> list[str]:
    return [c for c in links.get(task_id, [])
            if status.get(c) in ("ready", "running", "blocked")]


def _open_parents(links: dict, status: dict, task_id: str,
                  reverse: dict) -> list[str]:
    # reverse maps child -> parents
    return [p for p in reverse.get(task_id, [])
            if status.get(p) not in ("done", "archived")]


def select_cards(config: dict, boards: list[str] | None = None,
                 cache_db: Path | None = None,
                 board_root: Path | None = None,
                 state: dict | None = None) -> list[dict]:
    """Return eligible cards (read-only)."""
    cfg = config or load_config()
    state = state if state is not None else _load_state()
    boards = boards if boards is not None else dispatch_boards() + list(
        cfg.get("extra_boards") or [])
    seen_boards, deduped = set(), []
    for b in boards:
        if b not in seen_boards:
            seen_boards.add(b)
            deduped.append(b)
    boards = deduped
    root = Path(board_root or KANBAN_ROOT)
    cache_path = Path(cache_db or CACHE)
    if not cache_path.exists():
        return []
    try:
        ccon = sqlite3.connect(f"file:{cache_path}?mode=ro", uri=True)
        ccon.row_factory = sqlite3.Row
    except Exception:
        return []
    out: list[dict] = []
    now = time.time()
    try:
        for board in boards:
            db = root / board / "kanban.db"
            if not db.exists():
                continue
            try:
                kcon = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                kcon.row_factory = sqlite3.Row
                tasks = kcon.execute(
                    "SELECT * FROM tasks WHERE status=?",
                    ("ready",)).fetchall()
                links = {}
                reverse = {}
                for l in kcon.execute("SELECT parent_id,child_id FROM task_links"):
                    links.setdefault(l["parent_id"], []).append(l["child_id"])
                    reverse.setdefault(l["child_id"], []).append(l["parent_id"])
                status = {r["id"]: r["status"] for r in kcon.execute(
                    "SELECT id,status FROM tasks")}
                kcon.close()
            except Exception:
                continue
            for t in tasks:
                row = ccon.execute(
                    "SELECT task_class,confidence,priority,batch_eligible,"
                    "batch_confidence,content_hash FROM task_classifications "
                    "WHERE board=? AND task_id=? AND status='ok' "
                    "ORDER BY classified_at DESC LIMIT 1",
                    (board, t["id"])).fetchone()
                if row is None:
                    continue
                cls = str(row["task_class"] or "general")
                if cls not in (cfg.get("allow_classes") or []):
                    continue
                prio = int(row["priority"] or 0)
                if prio > int(cfg.get("max_priority", 1)):
                    continue
                if not bool(row["batch_eligible"]):
                    continue
                if float(row["batch_confidence"] or 0.0) < float(
                        cfg.get("min_confidence", 0.70)):
                    continue
                text = f"{t['title'] or ''}\n{t['body'] or ''}".lower()
                if any(str(k).lower() in text for k in
                       (cfg.get("deny_keywords") or [])):
                    continue
                if _active_children(links, status, t["id"]):
                    continue
                if _open_parents(links, status, t["id"], reverse):
                    continue
                key = f"{board}/{t['id']}"
                h = _hash(t["title"] or "", t["body"] or "")
                prev = state.get(key) or {}
                if prev.get("content_hash") == h:
                    if prev.get("status") in ("queued", "submitted", "applied"):
                        continue
                    if now - float(prev.get("enqueued_at") or 0) < float(
                            cfg.get("retry_after_s", 86400)):
                        continue
                out.append({"board": board, "task_id": t["id"],
                            "title": t["title"] or "", "body": t["body"] or "",
                            "task_class": cls, "priority": prio,
                            "content_hash": h, "assignee": t["assignee"],
                            "workspace_path": t["workspace_path"]})
                if len(out) >= int(cfg.get("max_jobs_per_run", 5)):
                    return out
    finally:
        ccon.close()
    return out


def build_request(card: dict, config: dict) -> dict:
    cfg = config or load_config()
    body = (card.get("body") or "").strip()
    limit = int(cfg.get("max_prompt_chars", 120000))
    prompt = (f"Board: {card['board']}\nTask: {card['title']}\n"
              f"Task class: {card['task_class']}\n\n{body}")
    if len(prompt) > limit:
        prompt = prompt[:limit] + "\n\n[truncated]"
    return {
        "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                     {"role": "user", "content": prompt}],
        "max_tokens": int(cfg.get("max_tokens", 2048)),
        "temperature": 0.2,
    }


def _block_card(board: str, task_id: str, reason: str) -> None:
    proc = subprocess.run(
        [str(HERMES_BIN), "kanban", "--board", board, "block", task_id,
         reason, "--kind", "transient"],
        capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(
            f"block {board}/{task_id} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[:300]}")


def produce(config: dict | None = None, *, apply: bool = False,
            limit: int | None = None, boards: list[str] | None = None,
            cache_db: Path | None = None, board_root: Path | None = None,
            state_path: Path | None = None, enqueue_fn=None,
            block_fn=None) -> list[dict]:
    cfg = config or load_config()
    if not cfg.get("enabled", True):
        return []
    state = _load_state(state_path)
    now = time.time()
    daily = int(cfg.get("max_jobs_per_day", 50))
    recent = sum(1 for v in state.values()
                 if isinstance(v, dict)
                 and now - float(v.get("enqueued_at") or 0) < 86400)
    if recent >= daily:
        return []
    remaining = daily - recent
    limit = remaining if limit is None else min(int(limit), remaining)
    cards = select_cards(cfg, boards=boards, cache_db=cache_db,
                         board_root=board_root, state=state)
    cards = cards[:max(0, int(limit))]
    results = []
    for card in cards:
        req = build_request(card, cfg)
        kind = ("output_heavy" if len(card["body"]) >= int(
            cfg.get("output_heavy_chars", 60000)) else "background")
        model = ob.choose_model(kind)
        rec = {"board": card["board"], "task_id": card["task_id"],
               "model": model, "kind": kind, "title": card["title"][:90]}
        if not apply:
            rec["action"] = "would-enqueue"
            results.append(rec)
            continue
        custom_id = "c-0"
        meta = {"cards": [{"custom_id": custom_id,
                           "board": card["board"],
                           "task_id": card["task_id"],
                           "content_hash": card["content_hash"],
                           "title": card["title"][:200]}]}
        try:
            job_id = (enqueue_fn or bq.enqueue)(
                [{"custom_id": custom_id, "body": req}], model=model,
                kind=kind, max_tokens=req["max_tokens"], meta=meta)
        except Exception as exc:  # noqa: BLE001
            rec.update(action="error", error=str(exc)[:300])
            results.append(rec)
            continue
        rec.update(action="enqueued", job_id=job_id)
        state[f"{card['board']}/{card['task_id']}"] = {
            "job_id": job_id, "content_hash": card["content_hash"],
            "enqueued_at": time.time(), "status": "queued",
        }
        if cfg.get("hold_while_batching", True):
            try:
                (block_fn or _block_card)(
                    card["board"], card["task_id"],
                    f"batch queued: {job_id} (auto)")
                state[f"{card['board']}/{card['task_id']}"]["blocked"] = True
                rec["held"] = True
            except Exception as exc:  # noqa: BLE001
                rec["hold_error"] = str(exc)[:200]
        _save_state(state, state_path)
        results.append(rec)
    return results


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Batch producer for answer-only cards")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--board", default=None, help="comma-separated board override")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    boards = ([b.strip() for b in args.board.split(",") if b.strip()]
              if args.board else None)
    recs = produce(apply=args.apply, limit=args.limit, boards=boards)
    if args.json:
        print(json.dumps(recs, indent=1))
    else:
        for r in recs:
            print(f"{r['action']:14} {r['board']}/{r['task_id']} "
                  f"{r['model']} {r.get('job_id') or ''} {r['title']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
