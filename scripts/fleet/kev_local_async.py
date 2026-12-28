#!/usr/bin/env python3
"""Explicit async/offline queue for the local Kev decision service.

There is deliberately no timer and no remote fallback. Producers enqueue only
ambiguous classifications/model choices; a manually started oneshot drains a
small number of jobs sequentially. Deterministic results remain available while
work is pending. Successful local decisions update the existing caches.
"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import kev_backends as kb
import kev_decisions as kd
import kev_model_policy as kmp
import task_classifier as tc

try:
    import yaml
except Exception:  # pragma: no cover - fleet venv supplies PyYAML
    yaml = None

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
CONFIG_PATH = BOT / "kev_local_async.yaml"
DEFAULTS = {
    "queue_db": str(BOT / "kev_local_async.db"),
    "log_path": str(BOT / "kev_local_async.jsonl"),
    "classification_cache_db": str(tc.DEFAULT_CACHE),
    "max_queue_depth": 32,
    "max_jobs_per_drain": 4,
    "max_attempts": 3,
    "timeout_s": 60,
    "max_load_per_cpu": 1.5,
    "max_swap_used_pct": 80,
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    source TEXT,
    latency_ms INTEGER,
    error TEXT NOT NULL DEFAULT '',
    UNIQUE(kind, cache_key)
);
CREATE INDEX IF NOT EXISTS idx_kev_local_async_pending
    ON jobs(status, created_at);
"""


def _config(config: dict | None = None) -> dict:
    return dict(DEFAULTS, **(config or {}))


def load_config(path: str | os.PathLike | None = None) -> dict:
    """Load the non-secret queue policy; malformed/missing input uses defaults."""
    p = Path(path or os.environ.get("HERMES_KEV_LOCAL_ASYNC_CONFIG", CONFIG_PATH))
    cfg = _config()
    try:
        raw = yaml.safe_load(p.read_text()) if yaml and p.exists() else {}
        if isinstance(raw, dict):
            cfg.update(raw)
    except Exception:
        pass
    return cfg


def _path(cfg: dict, key: str) -> Path:
    return Path(str(cfg[key])).expanduser()


def _connect(cfg: dict) -> sqlite3.Connection:
    path = _path(cfg, "queue_db")
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    con.commit()
    return con


def _depth(con: sqlite3.Connection) -> int:
    return int(con.execute(
        "SELECT count(*) FROM jobs WHERE status IN ('pending','running')"
    ).fetchone()[0])


def _log(cfg: dict, event: dict) -> None:
    """Append metadata only; never card contents or credentials."""
    try:
        path = _path(cfg, "log_path")
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.time(), "remote_spend_usd": 0.0, **event}
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")
    except OSError:
        pass


def _job_id(kind: str, cache_key: str) -> str:
    raw = f"{kind}\0{cache_key}".encode("utf-8", "replace")
    return "ka-" + hashlib.sha256(raw).hexdigest()[:24]


def _result(job_id: str | None, cache_key: str | None, status: str,
            depth: int, cache_hit: bool = False) -> dict:
    return {"job_id": job_id, "cache_key": cache_key, "status": status,
            "queue_depth": depth, "cache_hit": cache_hit}


def _classification_cache_valid(payload: dict, cfg: dict) -> bool:
    row = tc.lookup(payload["board"], payload["task_id"],
                    payload["content_hash"], cfg["classification_cache_db"])
    return row is not None


def _model_cache_valid(cache_key: str) -> bool:
    return kmp._cache_get(cache_key, 24) is not None


def _cache_valid(kind: str, cache_key: str, payload: dict, cfg: dict) -> bool:
    try:
        if kind == "classification":
            return _classification_cache_valid(payload, cfg)
        if kind == "model":
            return _model_cache_valid(cache_key)
    except Exception:
        return False
    return False


def _enqueue(kind: str, cache_key: str, payload: dict, cfg: dict) -> dict:
    job_id = _job_id(kind, cache_key)
    now = time.time()
    con = _connect(cfg)
    try:
        # Serialize the complete admission decision across producer processes.
        # Both new jobs and terminal-job reactivation consume the same budget.
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT status FROM jobs WHERE kind=? AND cache_key=?",
            (kind, cache_key)).fetchone()
        if existing:
            status = str(existing["status"])
            if status == "done" and _cache_valid(kind, cache_key, payload, cfg):
                out = _result(job_id, cache_key, status, _depth(con), cache_hit=True)
            elif status in ("done", "failed"):
                depth = _depth(con)
                if depth >= max(1, int(cfg["max_queue_depth"])):
                    out = _result(None, cache_key, "backpressure", depth)
                else:
                    con.execute(
                        """UPDATE jobs SET payload_json=?,status='pending',attempts=0,
                           updated_at=?,source=NULL,latency_ms=NULL,error='' WHERE job_id=?""",
                        (json.dumps(payload, separators=(",", ":"), default=str), now, job_id))
                    con.commit()
                    out = _result(job_id, cache_key, "pending", depth + 1)
            else:
                out = _result(job_id, cache_key, status, _depth(con))
        else:
            depth = _depth(con)
            if depth >= max(1, int(cfg["max_queue_depth"])):
                out = _result(None, cache_key, "backpressure", depth)
            else:
                try:
                    con.execute(
                        """INSERT INTO jobs
                           (job_id,kind,cache_key,payload_json,status,attempts,
                            created_at,updated_at)
                           VALUES (?,?,?,?, 'pending',0,?,?)""",
                        (job_id, kind, cache_key,
                         json.dumps(payload, separators=(",", ":"), default=str),
                         now, now))
                    con.commit()
                    out = _result(job_id, cache_key, "pending", depth + 1)
                except sqlite3.IntegrityError:
                    # A concurrent producer inserted the same unique key first.
                    out = _result(job_id, cache_key, "pending", _depth(con))
    finally:
        con.close()
    _log(cfg, {"event": "enqueue", "kind": kind, **out})
    return out


def enqueue_classification(card: dict, config: dict | None = None,
                           classifier_config: dict | None = None) -> dict:
    """Idempotently enqueue one ambiguous card for local classification."""
    cfg = _config(config)
    card = dict(card)
    board = str(card.get("board") or "central")
    task_id = str(card.get("id") or card.get("task_id") or "").strip()
    if not task_id:
        raise ValueError("classification job requires card id/task_id")
    chash = str(card.get("content_hash") or tc.content_hash(
        card.get("title") or "", card.get("body") or "",
        card.get("skills") or "", card.get("assignee") or ""))
    cache_key = f"{board}\0{task_id}\0{chash}"
    clf_cfg = (dict(classifier_config) if classifier_config is not None
               else tc.load_config())
    det = kd._deterministic(card)
    if kd.deterministic_high_confidence(det, clf_cfg):
        con = _connect(cfg)
        try:
            depth = _depth(con)
        finally:
            con.close()
        out = _result(None, cache_key, "skipped_deterministic", depth, True)
        _log(cfg, {"event": "enqueue", "kind": "classification", **out})
        return out
    payload = {"card": card, "board": board, "task_id": task_id,
               "content_hash": chash, "queued_at": time.time()}
    return _enqueue("classification", cache_key, payload, cfg)


def enqueue_model_decision(row: dict, candidates: list[dict],
                           band_info: dict | None, tier_name: str | None = None,
                           config: dict | None = None,
                           backend_config: dict | None = None) -> dict:
    """Idempotently enqueue an ambiguous choice among eligible candidates."""
    cfg = _config(config)
    backend = backend_config or kb.load_config()
    if not kb.should_use_llm(candidates, band_info, backend):
        con = _connect(cfg)
        try:
            depth = _depth(con)
        finally:
            con.close()
        out = _result(None, None, "skipped_deterministic", depth, True)
        _log(cfg, {"event": "enqueue", "kind": "model", **out})
        return out
    row = dict(row)
    if not row.get("card_content_hash"):
        raw = f"{row.get('title') or ''}\n{row.get('body') or ''}".encode()
        row["card_content_hash"] = hashlib.sha256(raw).hexdigest()[:16]
    cache_key = kb.decision_cache_key(row, candidates, band_info, backend)
    tier = str(tier_name or (band_info or {}).get("requested_band")
               or (band_info or {}).get("band") or "standard")
    # Persist the decision policy that defined the cache key. A later policy
    # change gets a new key; it must not alter an already queued decision.
    payload = {"row": row, "candidates": candidates,
               "band_info": band_info or {}, "tier_name": tier,
               "backend_config": backend,
               "prompt_version": backend.get("prompt_version")}
    return _enqueue("model", cache_key, payload, cfg)


def _capacity(cfg: dict) -> tuple[bool, str, dict]:
    """Fail safe under load/swap pressure without consuming a queue item."""
    try:
        load1 = float(os.getloadavg()[0])
    except (OSError, AttributeError):
        load1 = 0.0
    cpus = max(1, int(os.cpu_count() or 1))
    swap_total = swap_free = 0
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("SwapTotal:"):
                swap_total = int(line.split()[1])
            elif line.startswith("SwapFree:"):
                swap_free = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    swap_used_pct = (100.0 * (swap_total - swap_free) / swap_total
                     if swap_total > 0 else 0.0)
    metrics = {"load1": load1, "cpus": cpus,
               "swap_used_pct": round(swap_used_pct, 2)}
    if load1 > cpus * float(cfg["max_load_per_cpu"]):
        return False, "load_high", metrics
    if swap_used_pct > float(cfg["max_swap_used_pct"]):
        return False, "swap_high", metrics
    return True, "ok", metrics


class SupersededClassification(Exception):
    """A newer card classification has made this snapshot obsolete."""


def _classification_local(payload: dict, cfg: dict) -> str:
    card = dict(payload["card"])
    clf_cfg = tc.load_config()
    clf_cfg.update({
        "kev_local_enabled": True,
        "kev_remote_enabled": False,
        "kev_timeout_ms": int(float(cfg["timeout_s"]) * 1000),
        "kev_local_timeout_ms": int(float(cfg["timeout_s"]) * 1000),
    })
    raw = kd.classify_card(card, clf_cfg)
    if not isinstance(raw, dict):
        raise RuntimeError("local Kev returned no usable classification")
    raw = dict(raw, classifier="kev_local_async")
    result = tc.classify_card(card, classifier=lambda _card: raw)
    row = dict(result, board=payload["board"], task_id=payload["task_id"],
               content_hash=payload["content_hash"],
               axes_json=json.dumps(result.get("axes") or {}),
               requirements_json=json.dumps(result.get("requirements") or {}),
               # Snapshot time, not completion time, defines authority. A
               # delayed worker must never outrank a newer card observation.
               status="ok", error="", classified_at=payload["queued_at"])
    cache_path = Path(str(cfg.get("classification_cache_db")
                          or clf_cfg.get("cache_db") or tc.DEFAULT_CACHE)).expanduser()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = sqlite3.connect(cache_path)
    try:
        tc.ensure_cache(cache)
        # Lock through the stale check and publication so a concurrent cache
        # writer cannot insert a newer snapshot between them.
        cache.execute("BEGIN IMMEDIATE")
        newer = cache.execute(
            """SELECT 1 FROM task_classifications WHERE board=? AND task_id=?
               AND content_hash<>? AND classified_at>=? AND status='ok' LIMIT 1""",
            (payload["board"], payload["task_id"], payload["content_hash"],
             payload["queued_at"])).fetchone()
        if newer:
            raise SupersededClassification("newer card classification exists")
        tc.upsert(cache, row)
    finally:
        cache.close()
    return "kev_local_async"


def _model_local(payload: dict, cache_key: str, cfg: dict) -> str:
    candidates = list(payload["candidates"])
    row = dict(payload["row"])
    band_info = dict(payload.get("band_info") or {})
    backend = copy.deepcopy(payload.get("backend_config") or kb.load_config())
    backend["kev_local"] = dict(backend.get("kev_local") or {},
                                timeout_s=float(cfg["timeout_s"]))
    state = kmp._state(row, str(payload.get("tier_name") or "standard"),
                       candidates, band_info)
    questions = kmp._model_questions(candidates)
    resp = kb.call_backend("kev_local", state, questions, backend,
                           candidates, band_info)
    eligible = [str(c.get("model")) for c in candidates]
    if not kb.validate_answers(resp, eligible):
        raise RuntimeError("local Kev returned no eligible model choice")
    kmp._cache_put(cache_key, resp, "kev_local_async", durable=True)
    return "kev_local_async"


def _drain_locked(cfg: dict) -> dict:
    stats = {"claimed": 0, "done": 0, "failed": 0, "retried": 0, "superseded": 0,
             "skipped": "", "queue_depth": 0}
    con = _connect(cfg)
    try:
        # A previous drain may have died after claiming a job. The exclusive
        # drain lock guarantees no live peer is running while these are reset.
        con.execute("UPDATE jobs SET status='pending',updated_at=? WHERE status='running'",
                    (time.time(),))
        con.commit()
        jobs = con.execute(
            """SELECT * FROM jobs WHERE status='pending'
               ORDER BY created_at,job_id LIMIT ?""",
            (max(1, int(cfg["max_jobs_per_drain"])),)).fetchall()
        for job in jobs:
            allowed, reason, _metrics = _capacity(cfg)
            if not allowed:
                stats["skipped"] = reason
                break
            attempts = int(job["attempts"]) + 1
            claimed = con.execute(
                """UPDATE jobs SET status='running',attempts=?,updated_at=?
                   WHERE job_id=? AND status='pending'""",
                (attempts, time.time(), job["job_id"]))
            con.commit()
            if claimed.rowcount != 1:
                continue
            stats["claimed"] += 1
            depth = _depth(con)
            started = time.time()
            source = ""
            error = ""
            try:
                payload = json.loads(job["payload_json"])
                if job["kind"] == "classification":
                    # Compatibility for jobs queued before snapshot timestamps.
                    payload.setdefault("queued_at", float(job["created_at"]))
                    source = _classification_local(payload, cfg)
                elif job["kind"] == "model":
                    source = _model_local(payload, str(job["cache_key"]), cfg)
                else:
                    raise RuntimeError("unknown queue job kind")
                status = "done"
                stats["done"] += 1
            except SupersededClassification as exc:
                status = "superseded"
                error = str(exc)
                stats["superseded"] += 1
            except Exception as exc:  # noqa: BLE001 - recorded per job
                error = str(exc)[:800]
                if attempts < max(1, int(cfg["max_attempts"])):
                    status = "pending"
                    stats["retried"] += 1
                else:
                    status = "failed"
                    stats["failed"] += 1
            latency_ms = int((time.time() - started) * 1000)
            con.execute(
                """UPDATE jobs SET status=?,updated_at=?,source=?,latency_ms=?,error=?
                   WHERE job_id=? AND status='running'""",
                (status, time.time(), source, latency_ms, error, job["job_id"]))
            con.commit()
            _log(cfg, {"event": "result", "job_id": job["job_id"],
                       "kind": job["kind"], "status": status,
                       "source": source, "latency_ms": latency_ms,
                       "queue_depth": depth, "cache_hit": False,
                       "error": error})
        stats["queue_depth"] = _depth(con)
    finally:
        con.close()
    return stats


def drain(config: dict | None = None) -> dict:
    """Drain a bounded batch sequentially; only one process may drain."""
    cfg = _config(config)
    allowed, reason, metrics = _capacity(cfg)
    if not allowed:
        con = _connect(cfg)
        try:
            depth = _depth(con)
        finally:
            con.close()
        stats = {"claimed": 0, "done": 0, "failed": 0, "retried": 0,
                 "skipped": reason, "queue_depth": depth}
        _log(cfg, {"event": "drain_skipped", **stats, **metrics})
        return stats
    lock_path = _path(cfg, "queue_db").with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            con = _connect(cfg)
            try:
                depth = _depth(con)
            finally:
                con.close()
            return {"claimed": 0, "done": 0, "failed": 0, "retried": 0,
                    "skipped": "already_running", "queue_depth": depth}
        try:
            return _drain_locked(cfg)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def status(config: dict | None = None) -> dict:
    cfg = _config(config)
    con = _connect(cfg)
    try:
        counts = {row["status"]: int(row["n"]) for row in con.execute(
            "SELECT status,count(*) AS n FROM jobs GROUP BY status")}
        depth = _depth(con)
    finally:
        con.close()
    allowed, reason, metrics = _capacity(cfg)
    return {"jobs": counts, "queue_depth": depth,
            "capacity_ok": allowed, "capacity_reason": reason, **metrics}


def _json_arg(value: str) -> dict:
    raw = Path(value[1:]).read_text() if value.startswith("@") else value
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("JSON input must be an object")
    return obj


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Explicit local Kev async queue")
    action = ap.add_mutually_exclusive_group()
    action.add_argument("--enqueue-classification", metavar="JSON",
                        help="card object, or @path containing it")
    action.add_argument("--enqueue-model", metavar="JSON",
                        help="row/candidates/band_info object, or @path")
    action.add_argument("--drain", action="store_true")
    action.add_argument("--status", action="store_true")
    ap.add_argument("--config", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.enqueue_classification:
        out = enqueue_classification(_json_arg(args.enqueue_classification), cfg)
    elif args.enqueue_model:
        obj = _json_arg(args.enqueue_model)
        out = enqueue_model_decision(
            obj.get("row") or {}, obj.get("candidates") or [],
            obj.get("band_info") or {}, obj.get("tier_name"), cfg)
    elif args.drain:
        out = drain(cfg)
    else:
        out = status(cfg)
    if args.json or not args.drain:
        print(json.dumps(out, indent=1, default=str))
    else:
        print(" ".join(f"{key}={value}" for key, value in out.items()))
    if args.drain and (out.get("failed") or out.get("retried")):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
