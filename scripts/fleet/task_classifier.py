#!/usr/bin/env python3
"""task_classifier.py — asynchronous kanban card classification cache (WS5A).

Scans the kanban DBs read-only, classifies changed/new cards ahead of dispatch,
and writes a sidecar cache at ``~/.hermes/bot/classifications.db``. Dispatch
only reads this cache; it never calls the classifier inline.

The worker never writes to a kanban DB. A missing/stale cache row is handled by
the dispatcher with the deterministic fallback in ``task_capabilities``.

Usage:
  task_classifier.py --once [--limit N] [--board NAME] [--dry-run] [--json]
  task_classifier.py --lookup --board B --task-id T [--content-hash H]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
DEFAULT_CACHE = BOT / "classifications.db"
DEFAULT_BOARDS = HERMES / "kanban" / "boards"
DEFAULT_CENTRAL = HERMES / "kanban.db"
DEFAULT_CONFIG = BOT / "classifier.yaml"

for _p in (BOT / "src", HERE.parent / "engine" / "src", HERMES / "scripts", HERE):
    if _p.exists():
        sys.path.insert(0, str(_p))
try:
    import task_capabilities as tc  # type: ignore
except Exception:  # pragma: no cover
    tc = None


# ── config ──────────────────────────────────────────────────────────────────
def load_config(path: str | os.PathLike | None = None) -> dict:
    """Load classifier.yaml (PyYAML if available, tiny fallback parser)."""
    p = Path(path or os.environ.get("HERMES_CLASSIFIER_CONFIG", DEFAULT_CONFIG))
    if not p.exists():
        return {}
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    out: dict = {}
    for line in p.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, val = line.split(":", 1)
        val = val.strip().strip('"').strip("'")
        if val.lower() in ("true", "false"):
            out[key.strip()] = val.lower() == "true"
        elif val.isdigit():
            out[key.strip()] = int(val)
        else:
            out[key.strip()] = val
    return out


# ── cache ───────────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS task_classifications (
    board TEXT NOT NULL,
    task_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    task_class TEXT,
    risk TEXT,
    axes_json TEXT,
    complexity REAL,
    projected_context_tokens INTEGER,
    estimated_turns INTEGER,
    review_required INTEGER,
    urgency_prior TEXT,
    cost_sensitivity TEXT,
    confidence REAL,
    classifier TEXT,
    model_version TEXT,
    priority INTEGER DEFAULT 0,
    raw_priority INTEGER,
    batch_eligible INTEGER DEFAULT 0,
    batch_confidence REAL DEFAULT 0.0,
    requirements_json TEXT,
    status TEXT,
    error TEXT,
    classified_at REAL,
    PRIMARY KEY (board, task_id, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_task_class_latest
    ON task_classifications(board, task_id, classified_at);
"""


def ensure_cache(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # Migration-safe columns for caches created before batch eligibility.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(task_classifications)")}
    for name, decl in (("priority", "INTEGER DEFAULT 0"),
                       ("raw_priority", "INTEGER"),
                       ("batch_eligible", "INTEGER DEFAULT 0"),
                       ("batch_confidence", "REAL DEFAULT 0.0"),
                       ("requirements_json", "TEXT")):
        if name not in cols:
            conn.execute(f"ALTER TABLE task_classifications ADD COLUMN {name} {decl}")
    # Backfill: `priority` is the OPERATOR scale (0=background..4=urgent).
    # Older rows stored the raw kanban number (default 8, up to 99) there.
    # Only touch rows that have never been normalized; idempotent.
    conn.execute(
        """UPDATE task_classifications
              SET raw_priority = priority,
                  priority = CASE
                    WHEN urgency_prior IN ('urgent', 'critical', 'p0') THEN 4
                    WHEN urgency_prior = 'now' THEN 3
                    WHEN urgency_prior IN ('soon', 'normal', 'high') THEN 2
                    WHEN urgency_prior IN ('defer', 'low') THEN 1
                    WHEN urgency_prior IN ('batch', 'background') THEN 0
                    WHEN urgency_prior IS NULL OR urgency_prior = '' THEN
                      CASE WHEN priority >= 80 THEN 4
                           WHEN priority >= 20 THEN 3
                           WHEN priority >= 8 THEN 2
                           WHEN priority >= 1 THEN 1
                           ELSE 0 END
                    ELSE 2 END
            WHERE raw_priority IS NULL""")
    conn.commit()


def content_hash(title: str, body: str = "", skills=None, assignee: str = "") -> str:
    h = hashlib.sha256()
    for value in (title, body, skills, assignee):
        h.update(str(value or "").encode("utf-8", "replace"))
        h.update(b"\0")
    return h.hexdigest()


def _cached(conn: sqlite3.Connection, board: str, task_id: str,
            chash: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM task_classifications WHERE board=? AND task_id=? "
        "AND content_hash=? AND status='ok' LIMIT 1",
        (board, task_id, chash)).fetchone()
    return row is not None


def upsert(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(
        """INSERT INTO task_classifications
           (board, task_id, content_hash, task_class, risk, axes_json,
            complexity, projected_context_tokens, estimated_turns,
            review_required, urgency_prior, cost_sensitivity, confidence,
            classifier, model_version, priority, raw_priority, batch_eligible, batch_confidence,
            requirements_json, status, error, classified_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(board, task_id, content_hash) DO UPDATE SET
             task_class=excluded.task_class, risk=excluded.risk,
             axes_json=excluded.axes_json, complexity=excluded.complexity,
             projected_context_tokens=excluded.projected_context_tokens,
             estimated_turns=excluded.estimated_turns,
             review_required=excluded.review_required,
             urgency_prior=excluded.urgency_prior,
             cost_sensitivity=excluded.cost_sensitivity,
             confidence=excluded.confidence, classifier=excluded.classifier,
             model_version=excluded.model_version,
             priority=excluded.priority,
             raw_priority=excluded.raw_priority,
             batch_eligible=excluded.batch_eligible,
             batch_confidence=excluded.batch_confidence,
             requirements_json=excluded.requirements_json,
             status=excluded.status,
             error=excluded.error, classified_at=excluded.classified_at""",
        (row["board"], row["task_id"], row["content_hash"], row["task_class"],
         row["risk"], row["axes_json"], row["complexity"],
         row["projected_context_tokens"], row["estimated_turns"],
         int(bool(row["review_required"])), row["urgency_prior"],
         row["cost_sensitivity"], row["confidence"], row["classifier"],
         row["model_version"], int(row.get("priority") or 0),
         (int(row["raw_priority"]) if row.get("raw_priority") is not None else None),
         int(bool(row.get("batch_eligible", False))),
         float(row.get("batch_confidence") or 0.0),
         row.get("requirements_json") or "{}",
         row["status"], row["error"], row["classified_at"]))
    conn.commit()


def lookup(board: str, task_id: str, content_hash: str | None = None,
           cache_db: str | os.PathLike | None = None) -> dict | None:
    """Read one cached classification. Never raises; returns None on miss."""
    p = Path(cache_db or DEFAULT_CACHE).expanduser()
    if not p.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        if content_hash:
            row = con.execute(
                "SELECT * FROM task_classifications WHERE board=? AND task_id=? "
                "AND content_hash=? AND status='ok' LIMIT 1",
                (board, task_id, content_hash)).fetchone()
        else:
            row = con.execute(
                "SELECT * FROM task_classifications WHERE board=? AND task_id=? "
                "AND status='ok' ORDER BY classified_at DESC LIMIT 1",
                (board, task_id)).fetchone()
        con.close()
        if row is None:
            return None
        out = dict(row)
        try:
            out["axes"] = json.loads(out.pop("axes_json") or "{}")
        except Exception:
            out["axes"] = {}
        return out
    except Exception:
        return None


# ── card scan + classification ──────────────────────────────────────────────
def board_dbs(boards_dir: str | os.PathLike | None = None,
              central_db: str | os.PathLike | None = None
              ) -> list[tuple[str, Path]]:
    boards = Path(boards_dir or DEFAULT_BOARDS).expanduser()
    central = Path(central_db or DEFAULT_CENTRAL).expanduser()
    out: list[tuple[str, Path]] = []
    if central.exists():
        out.append(("central", central))
    if boards.exists():
        for db in sorted(boards.glob("*/kanban.db")):
            out.append((db.parent.name, db))
    return out


def _cards(db: Path, limit: int) -> list[dict]:
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    except Exception:
        return []
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
        if "id" not in cols or "title" not in cols:
            return []
        def col(name: str, fallback: str = "''") -> str:
            return name if name in cols else f"{fallback} AS {name}"
        select = [
            "id", "coalesce(title,'') AS title", "coalesce(body,'') AS body",
            col("assignee"), col("status"), col("skills"),
            col("priority", "0"), col("urgency"), col("created_at", "0"),
        ]
        where = "WHERE status NOT IN ('archived')" if "status" in cols else ""
        order = "ORDER BY priority DESC, created_at DESC" if "priority" in cols else ""
        rows = con.execute(
            f"SELECT {', '.join(select)} FROM tasks {where} {order} LIMIT ?",
            (max(1, int(limit)),)).fetchall()
        names = ["id", "title", "body", "assignee", "status", "skills",
                 "priority", "urgency", "created_at"]
        return [dict(zip(names, r)) for r in rows]
    except Exception:
        return []
    finally:
        con.close()


def _urgency_prior(urgency: str | None) -> str | None:
    u = (urgency or "").strip().lower()
    return u or None


def operator_priority(urgency: str | None, priority=None) -> int:
    """Delegate to task_capabilities (single source of the 0..4 mapping)."""
    if tc is not None and hasattr(tc, "operator_priority"):
        return tc.operator_priority(urgency, priority)
    u = (urgency or "").strip().lower()  # pragma: no cover - degraded deploy
    if u in ("urgent", "critical", "p0"):
        return 4
    if u == "now":
        return 3
    if u in ("soon", "normal", "high"):
        return 2
    if u in ("defer", "low"):
        return 1
    if u in ("batch", "background"):
        return 0
    return 2


def _raw_priority(value) -> int:
    """Normalize malformed/non-numeric board priority without aborting a run."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _cost_sensitivity(urgency: str | None) -> str:
    u = (urgency or "").strip().lower()
    if u in ("now", "urgent", "high"):
        return "low"
    if u in ("defer", "low"):
        return "high"
    if u in ("batch", "background"):
        return "very_high"
    return "normal"


def _heuristic_fields(card: dict) -> tuple[float, int, int]:
    text = f"{card.get('title') or ''}\n{card.get('body') or ''}"
    complexity = round(min(1.0, len(text) / 8000.0), 3)
    projected = min(1_000_000, max(4096, (len(text) // 4) * 6))
    turns = 1 + min(20, len(card.get("body") or "") // 4000)
    return complexity, projected, turns


def _fallback(card: dict) -> dict:
    return {"task_class": "general", "risk": "docs", "review_required": False,
            "confidence": 0.2, "classifier": "fallback", "axes": {}}


def _http_classifier(card: dict, url: str, timeout_ms: int) -> dict | None:
    try:
        body = json.dumps({
            "title": card.get("title") or "",
            "body": card.get("body") or "",
            "labels": card.get("skills") or "",
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=max(0.01, timeout_ms / 1000.0)) as r:
            obj = json.loads(r.read().decode("utf-8", "replace"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def classify_card(card: dict, classifier=None) -> dict:
    result = None
    if classifier is not None:
        try:
            result = classifier(card)
        except Exception:
            result = None
    if not isinstance(result, dict):
        if tc is not None:
            try:
                result = tc.classify_task(
                    card.get("title") or "", card.get("body") or "",
                    card.get("skills") or "")
            except Exception:
                result = None
    if not isinstance(result, dict):
        result = _fallback(card)
    cls = str(result.get("task_class") or "general")
    axes = result.get("axes")
    if not isinstance(axes, dict) and tc is not None:
        try:
            axes = dict(tc.requirement_for(cls).axes)
        except Exception:
            axes = {}
    complexity, projected, turns = _heuristic_fields(card)
    return {
        "task_class": cls,
        "risk": str(result.get("risk") or "docs"),
        "review_required": bool(result.get("review_required", False)),
        "confidence": float(result.get("confidence") or 0.2),
        "classifier": str(result.get("classifier") or "deterministic"),
        "model_version": str(result.get("model_version") or ""),
        "axes": axes or {},
        "complexity": complexity,
        "projected_context_tokens": projected,
        "estimated_turns": turns,
        "urgency_prior": _urgency_prior(card.get("urgency")),
        "cost_sensitivity": _cost_sensitivity(card.get("urgency")),
        "priority": operator_priority(card.get("urgency"), card.get("priority")),
        "raw_priority": _raw_priority(card.get("priority")),
        # Kev (or a future sidecar) decides batch eligibility; the
        # deterministic fallback is always non-batch (safe).
        "batch_eligible": bool(result.get("batch_eligible", False)),
        "batch_confidence": float(result.get("batch_confidence") or 0.0),
        "requirements": result.get("requirements") or {"axes": axes or {}},
    }


def run_once(cache_db: str | os.PathLike | None = None,
             boards: list[tuple[str, Path]] | None = None,
             limit: int | None = None, dry_run: bool = False,
             classifier=None, config: dict | None = None) -> dict:
    cfg = config if config is not None else load_config()
    cache_path = Path(cache_db or cfg.get("cache_db") or DEFAULT_CACHE).expanduser()
    boards = boards if boards is not None else board_dbs(
        cfg.get("boards_dir"), cfg.get("central_db"))
    limit = int(limit if limit is not None else cfg.get("max_cards_per_run") or 200)
    url = str(cfg.get("classifier_url") or "").strip()
    timeout_ms = int(cfg.get("per_card_timeout_ms") or 50)
    if classifier is None and url:
        classifier = lambda c: _http_classifier(c, url, timeout_ms)  # noqa: E731
    if classifier is None and not url and cfg.get("kev_enabled", False):
        try:
            import kev_decisions  # type: ignore
            classifier = lambda c: kev_decisions.classify_card(c, cfg)  # noqa: E731
        except Exception:
            classifier = None

    stats = {"scanned": 0, "cached": 0, "classified": 0, "written": 0,
             "errors": 0, "boards": 0}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = sqlite3.connect(cache_path)
    ensure_cache(cache)
    try:
        pending: list[tuple[str, dict, str]] = []
        for board, db in boards:
            if len(pending) >= limit:
                break
            stats["boards"] += 1
            remaining = max(1, limit - len(pending))
            for card in _cards(db, remaining):
                stats["scanned"] += 1
                chash = content_hash(card.get("title") or "",
                                     card.get("body") or "",
                                     card.get("skills") or "",
                                     card.get("assignee") or "")
                if _cached(cache, board, str(card["id"]), chash):
                    stats["cached"] += 1
                    continue
                card = dict(card)
                card["board"] = board
                pending.append((board, card, chash))
                if len(pending) >= limit:
                    break

        def _work(item):
            board, card, chash = item
            try:
                return board, card, chash, classify_card(card, classifier), None
            except Exception as exc:  # noqa: BLE001
                return board, card, chash, None, str(exc)

        concurrency = max(1, int(cfg.get("kev_concurrency") or 1))
        if concurrency > 1 and len(pending) > 1:
            with ThreadPoolExecutor(max_workers=concurrency) as ex:
                results = list(ex.map(_work, pending))
        else:
            results = [_work(item) for item in pending]

        for board, card, chash, result, err in results:
            if err or not isinstance(result, dict):
                stats["errors"] += 1
                if not dry_run:
                    upsert(cache, {
                        "board": board, "task_id": str(card["id"]),
                        "content_hash": chash, "task_class": "general",
                        "risk": "docs", "axes_json": "{}", "complexity": 0,
                        "projected_context_tokens": 0, "estimated_turns": 0,
                        "review_required": 0, "urgency_prior": None,
                        "cost_sensitivity": "normal", "confidence": 0,
                        "classifier": "error", "model_version": "",
                        "priority": operator_priority(card.get("urgency"),
                                                       card.get("priority")),
                        "raw_priority": _raw_priority(card.get("priority")),
                        "batch_eligible": 0, "batch_confidence": 0.0,
                        "requirements_json": "{}",
                        "status": "error", "error": str(err or "no result"),
                        "classified_at": time.time()})
                continue
            row = dict(result, board=board, task_id=str(card["id"]),
                       content_hash=chash,
                       axes_json=json.dumps(result.get("axes") or {}),
                       requirements_json=json.dumps(result.get("requirements") or {}),
                       status="ok", error="", classified_at=time.time())
            if not dry_run:
                upsert(cache, row)
                stats["written"] += 1
            stats["classified"] += 1
    finally:
        cache.close()
    return stats


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Async kanban card classifier (WS5A)")
    ap.add_argument("--once", action="store_true", help="run one scan (default)")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--board", action="append", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--cache-db", default=None)
    ap.add_argument("--lookup", action="store_true")
    ap.add_argument("--task-id", default=None)
    ap.add_argument("--content-hash", default=None)
    args = ap.parse_args(argv)

    if args.lookup:
        if not args.board or not args.task_id:
            ap.error("--lookup requires --board and --task-id")
        row = lookup(args.board[0], args.task_id, args.content_hash, args.cache_db)
        print(json.dumps(row, indent=1) if row else "{}")
        return 0 if row else 1

    boards = board_dbs()
    if args.board:
        wanted = set(args.board)
        boards = [(name, db) for name, db in boards if name in wanted]
    stats = run_once(cache_db=args.cache_db, boards=boards,
                     limit=args.limit, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(stats, indent=1))
    else:
        print(f"[classifier] scanned={stats['scanned']} "
              f"cached={stats['cached']} classified={stats['classified']} "
              f"written={stats['written']} errors={stats['errors']}",
              file=sys.stderr)
    return 0 if stats["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
