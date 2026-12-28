#!/usr/bin/env python3
"""coordinator_place.py — turn coordinator chain leases into remote work.

Runs on the board-owning node (node-a). Each pass:

  1. Picks the top ready card per dispatch-enabled board.
  2. Asks the coordinator to place the card's active chain.
  3. If the coordinator picks this node, the normal local dispatcher keeps the
     card (the lease is released; nothing else happens).
  4. If it picks another node, the card is blocked (transient, "leased to
     <node>") so the local dispatcher cannot duplicate it, and a work item is
     pushed to that node over the existing SSH trust.
  5. Collects finished `done/*.json` items from the executors and writes the
     result back to the local board (unblock -> comment -> complete/block).

Nothing here deletes work. If the coordinator is unreachable the pass is a
no-op (local dispatch continues, fail-open).

Usage:
  coordinator_place.py --once [--dry-run] [--limit N] [--board B,C] [--json]
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fleet_coordinator as fc  # type: ignore
except Exception:  # noqa: BLE001
    fc = None  # type: ignore
try:
    import quality_bands as qb  # type: ignore
except Exception:  # noqa: BLE001
    qb = None  # type: ignore

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
for _p in (BOT / "src", BOT, HERE.parent / "engine" / "src"):
    if str(_p) not in sys.path and _p.exists():
        sys.path.insert(0, str(_p))
KANBAN = HERMES / "kanban" / "boards"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
BOARD_REPOS = BOT / "board_repos.json"
CONFIG = BOT / "coordinator_place.yaml"
STATE = BOT / "coordinator_place_state.json"
LOCK = BOT / ".coordinator_place.lock"
LOG = BOT / "coordinator_place.jsonl"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))
SERVER = os.environ.get("COORDINATOR_SERVER", "http://node-f.fips:9110")
REMOTE_DIR = "~/.hermes/bot/remote_work"

DEFAULTS = {
    "server": SERVER,
    "tokens": 50000,
    "answer_tokens": 8000,
    "network": "auto",
    "max_boards": 20,
    "max_placements_per_pass": 3,
    "local_cooldown_s": 900,
    "max_attempts": 2,
    "max_runtime_s": 5400,
    "executors": ["node-g", "node-e", "node-c"],
    "self": "node-a",
    "dry_run_workers": False,
    # "auto" = resolve through the task-type quality bands; a concrete id is a
    # deliberate static pin (rollback path).
    "model": "auto",
}
SESSION_LIMIT_MARKERS = ("active session limit",)


def _is_session_limit(summary: str) -> bool:
    low = (summary or "").lower()
    return any(m in low for m in SESSION_LIMIT_MARKERS)


FALLBACK_MODEL = "deepseek/deepseek-flash"
_PRICE_CACHE: dict[str, float] = {}
ANSWER_CLASSES = {"docs", "research", "general", "summary", "extraction"}


def _yaml(path: Path) -> dict:
    try:
        import yaml
        data = yaml.safe_load(path.read_text()) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_config(path: Path | None = None) -> dict:
    cfg = dict(DEFAULTS)
    cfg.update(_yaml(Path(path or CONFIG)))
    return cfg


def _read(path: Path, default):
    try:
        data = json.loads(path.read_text())
        return data
    except Exception:
        return default


def _write(path: Path, value) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True))
    tmp.replace(p)


def _persist(state: dict, state_path: Path | None) -> None:
    if state_path is None:
        return
    try:
        _write(state_path, state)
    except Exception:
        pass


def _infer_repo(board: str, task: dict, repos: dict | None) -> str:
    """Resolve the checkout name from the card first, board map second.

    Multi-repo boards (contextvm-services) share one board-level repo, so the
    card workspace is the authoritative hint. Handles both
    `<home>/repos/<repo>/.worktrees/...` and `<home>/<repo>/.worktrees/...`.
    """
    wp = str(task.get("workspace_path") or "")
    if "/.worktrees/" in wp:
        base = wp.split("/.worktrees/")[0].rstrip("/")
        name = base.split("/")[-1] if base else ""
        if name and name not in (".hermes", "worktrees", "repos"):
            return name
    m = re.search(r"/repos/([^/]+)", wp)
    if m:
        return m.group(1)
    return str((repos or {}).get(board) or "").strip()


def _post(server: str, path: str, payload: dict, timeout: float = 10.0) -> dict:
    url = server.rstrip("/") + path
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except Exception as exc:  # noqa: BLE001
        return {"decision": "error", "reason": f"{type(exc).__name__}: {exc}"}


def _get(server: str, path: str, timeout: float = 10.0) -> dict:
    url = server.rstrip("/") + path
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read() or b"{}")
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _ssh(host: str, command: str, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, command],
        capture_output=True, text=True, timeout=timeout)


def _hash(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update((p or "").encode("utf-8", "replace"))
        h.update(b"\0")
    return h.hexdigest()


def _board_db(board: str, board_root: Path | None = None) -> Path:
    return Path(board_root or KANBAN) / board / "kanban.db"


def _connect_ro(board: str, board_root: Path | None = None) -> sqlite3.Connection | None:
    db = _board_db(board, board_root)
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con
    except Exception:
        return None


def top_ready(board: str, board_root: Path | None = None) -> dict | None:
    con = _connect_ro(board, board_root)
    if con is None:
        return None
    try:
        row = con.execute(
            "SELECT * FROM tasks WHERE status=? "
            "ORDER BY priority DESC, created_at ASC LIMIT 1", ("ready",)).fetchone()
        return dict(row) if row else None
    except Exception:
        return None
    finally:
        con.close()


def task_status(board: str, task_id: str, board_root: Path | None = None) -> str | None:
    con = _connect_ro(board, board_root)
    if con is None:
        return None
    try:
        row = con.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        return row[0] if row else None
    finally:
        con.close()


def _blocked_by_lease(board: str, task_id: str, lease_id: str) -> bool:
    db = _board_db(board)
    if not db.exists():
        return False
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = con.execute(
            "SELECT body FROM task_comments WHERE task_id=? "
            "ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
        con.close()
        return bool(row and lease_id in (row[0] or ""))
    except Exception:
        return False


def _cli(board: str, *args: str, timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(HERMES_BIN), "kanban", "--board", board, *args],
        capture_output=True, text=True, timeout=timeout)


def _block(board: str, task_id: str, reason: str) -> None:
    proc = _cli(board, "block", task_id, reason, "--kind", "transient")
    if proc.returncode != 0:
        raise RuntimeError(
            f"block {board}/{task_id} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[:200]}")


def _dispatch_local(board: str) -> bool:
    """Run the board's local dispatcher for one card (lease-managed board)."""
    try:
        proc = _cli(board, "dispatch", "--max", "1", timeout=120)
        return proc.returncode == 0
    except Exception:
        return False


def _release_to_ready(board: str, task_id: str, reason: str) -> bool:
    """Return a remotely-run card to ready without a `reclaimed` run.

    `kanban reclaim` closes the run as reclaimed, which the global loop guard
    counts as a failure. A remote offload retry is not a spawn loop, so close
    the run as a neutral outcome and hand the card back to the placer.
    """
    db = _board_db(board)
    if not db.exists():
        return False
    try:
        con = sqlite3.connect(str(db), timeout=20)
        now = int(time.time())
        con.execute(
            "UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, "
            "current_run_id=NULL, worker_pid=NULL WHERE id=? "
            "AND status NOT IN ('done','archived')", (task_id,))
        con.execute(
            "UPDATE task_runs SET status='done', outcome='remote_retry', "
            "ended_at=? WHERE task_id=? AND status='running'", (now, task_id))
        con.commit()
        con.close()
        return True
    except Exception:
        return False


def _claim(board: str, task_id: str, ttl_s: int) -> None:
    proc = _cli(board, "claim", task_id, "--ttl", str(int(ttl_s)))
    if proc.returncode != 0:
        raise RuntimeError(
            f"claim {board}/{task_id} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[:200]}")


def _reclaim(board: str, task_id: str, reason: str = "") -> None:
    args = ["reclaim", task_id]
    if reason:
        args += ["--reason", reason]
    _cli(board, *args)


def _unblock(board: str, task_id: str, reason: str = "") -> None:
    args = ["unblock", task_id]
    if reason:
        args += ["--reason", reason]
    _cli(board, *args)


def _comment(board: str, task_id: str, text: str) -> None:
    _cli(board, "comment", task_id, text)


def _complete(board: str, task_id: str, summary: str) -> None:
    _cli(board, "complete", task_id, "--result", summary)


def _stale_dispatch_gate(board: str, tid: str) -> tuple[bool, str]:
    """Lazy, fail-open project/stale gate for remote placement."""
    try:
        import stale_work_guard as sg  # type: ignore
        allowed, reason = sg.task_gate(board, tid)
        # Unknown/missing boards are not a stale signal; let the existing
        # dispatcher surface the real error instead of silently dropping work.
        if reason in ("board_db_missing", "task_missing"):
            return True, reason
        return allowed, reason
    except Exception:
        return True, "guard_unavailable"


def _class_of(board: str, task_id: str) -> str:
    p = BOT / "classifications.db"
    if not p.exists():
        return "coding"
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        row = con.execute(
            "SELECT task_class FROM task_classifications WHERE board=? AND "
            "task_id=? AND status='ok' ORDER BY classified_at DESC LIMIT 1",
            (board, task_id)).fetchone()
        con.close()
        return str(row[0]) if row else "coding"
    except Exception:
        return "coding"


def _task_meta(board: str, task_id: str) -> dict:
    """Risk/review flags from the classifier cache (for band parity)."""
    p = BOT / "classifications.db"
    if not p.exists():
        return {}
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT risk, review_required FROM task_classifications "
            "WHERE board=? AND task_id=? AND status='ok' "
            "ORDER BY classified_at DESC LIMIT 1",
            (board, task_id)).fetchone()
        con.close()
        return dict(row) if row else {}
    except Exception:
        return {}


def _profile_for(assignee: str | None, executors: list[str]) -> str:
    a = str(assignee or "").strip()
    if a.startswith("worker-"):
        return a
    return "worker-base"


def _model_prices(models: list[str]) -> dict[str, float]:
    """Cheapest effective $/M for each model, from the live router."""
    out: dict[str, float] = {}
    try:
        import flat_router as fr  # type: ignore
    except Exception:
        return out
    for model in models:
        if model in _PRICE_CACHE:
            out[model] = _PRICE_CACHE[model]
            continue
        try:
            cands = fr.select_provider(model, task_type="coding")
            delivery = [c for c in cands
                        if getattr(c, "name", "fallback") != "fallback"
                        and math.isfinite(getattr(c, "effective_cost", float("inf")))]
            if delivery:
                price = min(float(c.effective_cost) for c in delivery)
                _PRICE_CACHE[model] = price
                out[model] = price
        except Exception:
            continue
    return out


def resolve_item_model(board: str, task: dict, cls: str,
                       cfg: dict) -> tuple[str, str | None, str | None]:
    """Return (model, band, source) for one card.

    Manual override wins only when it meets the task band; the known-broken
    model_map is applied first (gpt-5.5 -> flash). If no band resolver is
    available, fall back to the configured static model / flash.
    """
    raw_override = str(task.get("model_override") or "")
    override = (cfg.get("model_map") or {}).get(raw_override, raw_override)
    key = f"{board}/{task.get('id')}"
    applied = _read(BOT / "quality_band_applied.json", {})
    kev_state = _read(BOT / "kev_applied_models.json", {})
    manual_ignored = False
    if override and key not in applied and key not in kev_state:
        # Active models are policy-owned. A manual pin is ignored; the band
        # resolver picks the model instead.
        manual_ignored = True
        override = ""
    if qb is None:
        fallback = (cfg.get("model_map") or {}).get(raw_override, raw_override)
        if not fallback or fallback == "auto":
            fallback = FALLBACK_MODEL
        return fallback, None, "no_quality_bands"
    meta = _task_meta(board, task["id"])
    risk = task.get("risk") or meta.get("risk")
    review = bool(task.get("review_required")
                  if task.get("review_required") is not None
                  else meta.get("review_required"))
    try:
        base = qb.resolve_candidates(
            cls, priority=task.get("priority"), urgency=task.get("urgency"),
            risk=risk, review_required=review)
        prices = _model_prices(list(base.get("models") or []))
        res = qb.resolve_model(
            cls, priority=task.get("priority"), urgency=task.get("urgency"),
            risk=risk, review_required=review,
            override=override or None, prices=prices)
        model = res.get("model")
        if model:
            source = ("ignored_manual_override" if manual_ignored
                      else res.get("source"))
            return str(model), res.get("band"), source
    except Exception:
        pass
    fallback = override
    if not fallback or fallback == "auto":
        fallback = FALLBACK_MODEL
    return str(fallback), None, "resolver_failed"


def build_item(board: str, task: dict, lease: dict, cfg: dict,
               repo: str) -> dict:
    cls = _class_of(board, task["id"])
    answer = cls in ANSWER_CLASSES
    model, band, model_source = resolve_item_model(board, task, cls, cfg)
    stale_allowed, stale_reason = _stale_dispatch_gate(board, task["id"])
    return {
        "lease_id": lease["id"],
        "board": board,
        "task_id": task["id"],
        "title": task.get("title") or "",
        "body": (task.get("body") or "")[:120000],
        "assignee": task.get("assignee"),
        "profile": _profile_for(task.get("assignee"), cfg.get("executors") or []),
        "repo": repo or "",
        "workspace_path": task.get("workspace_path") or "",
        "task_class": cls,
        "answer_only": answer,
        "model": model,
        "band": band,
        "model_source": model_source,
        "stale_allowed": stale_allowed,
        "stale_reason": stale_reason,
        "chain_root": (lease.get("chain_id") or "").split("/")[-1],
        "chain_tasks": lease.get("task_ids") or [task["id"]],
        "owner": cfg.get("self") or "node-a",
        "created_ts": time.time(),
        "max_runtime_s": int(cfg.get("max_runtime_s") or 5400),
    }


def _prompt(item: dict) -> str:
    repo = item.get("repo") or ""
    return (
        f"You are an offload worker on node {os.uname().nodename}. "
        f"Board: {item['board']}. Task: {item['title']}.\n"
        f"BUDGET_TASK_ID: {item.get('task_id')}\n"
        f"Repo/workspace: {repo or item.get('workspace_path') or '$HOME'}.\n\n"
        f"{item.get('body') or ''}\n\n"
        "Do the work directly. Commit and push verified milestones when the "
        "task changes code. Write your FULL final report to REPORT.md in the "
        "working directory BEFORE your final reply. Do not run any `hermes "
        "kanban` write commands and do not modify a kanban board: the owner "
        "node applies your result."
    )


def _push(host: str, item: dict) -> bool:
    payload = json.dumps(item, separators=(",", ":"))
    proc = _ssh(host,
                f"mkdir -p {REMOTE_DIR}/pending {REMOTE_DIR}/running "
                f"{REMOTE_DIR}/done {REMOTE_DIR}/rc && "
                f"cat > {REMOTE_DIR}/pending/{item['lease_id']}.json <<'JSON'\n"
                f"{payload}\nJSON", timeout=30)
    return proc.returncode == 0


def _profiles_on(host: str, state: dict, cfg: dict, now: float,
                 force: bool = False) -> set[str]:
    """Cached list of profiles installed on an executor (SSH, 10 min TTL)."""
    cache = state.get("_profiles") if isinstance(state.get("_profiles"), dict) else {}
    rec = cache.get(host) or {}
    ttl = float(cfg.get("profile_cache_s") or 600)
    if not force and rec.get("names") and now - float(rec.get("ts") or 0) < ttl:
        return set(rec["names"])
    proc = _ssh(host, "ls ~/.hermes/profiles 2>/dev/null", timeout=15)
    names = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    cache[host] = {"ts": now, "names": names}
    state["_profiles"] = cache
    return set(names)


def _profile_available(host: str, profile: str, state: dict, cfg: dict,
                       now: float) -> bool:
    if not profile:
        return True
    names = _profiles_on(host, state, cfg, now)
    if profile not in names:
        # The cache may predate a profile install; re-query once.
        names = _profiles_on(host, state, cfg, now, force=True)
    if not names:
        return False  # fail closed: never lease to a node we cannot inspect
    return profile in names


def _remote_done(host: str) -> list[dict]:
    proc = _ssh(host, f"cat {REMOTE_DIR}/done/*.json 2>/dev/null || true",
                timeout=25)
    out = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if isinstance(rec, dict):
                out.append(rec)
        except Exception:
            continue
    return out


def _remote_cleanup(host: str, lease_id: str) -> None:
    _ssh(host, f"rm -f {REMOTE_DIR}/done/{lease_id}.json "
               f"{REMOTE_DIR}/running/{lease_id}.json "
               f"{REMOTE_DIR}/rc/{lease_id} "
               f"{REMOTE_DIR}/pending/{lease_id}.json", timeout=15)


def _local_cooldown(state: dict, key: str, cfg: dict, now: float) -> bool:
    rec = state.get(key) or {}
    return (rec.get("status") == "local"
            and now - float(rec.get("ts") or 0) < float(cfg["local_cooldown_s"]))


def _writeback(item: dict, cfg: dict, *, dry_run: bool = False) -> str:
    board, tid = item["board"], item["task_id"]
    status = task_status(board, tid)
    if status in ("done", "archived"):
        return "skipped-done"
    rc = int(item.get("rc") or 0)
    summary = (item.get("summary") or "").strip()
    if not summary:
        summary = f"remote offload rc={rc} on {item.get('node') or '?'}"
    summary = " ".join(summary.split())[:1500]
    if dry_run:
        return "would-writeback"
    try:
        if status == "blocked":
            _unblock(board, tid, f"remote result ready ({item.get('lease_id')})")
        elif status == "running" and rc != 0:
            _release_to_ready(board, tid, f"remote offload rc={rc}")
        _comment(board, tid,
                 f"Remote offload on {item.get('node')} (lease "
                 f"{item.get('lease_id')}): rc={rc}\n\n{summary}")
        if rc == 0 and not _is_session_limit(summary):
            _complete(board, tid, summary[:600])
            return "done"
        if rc == 0 and _is_session_limit(summary):
            # A worker that could not acquire a session slot did not run the
            # task. Completing it hides the work and wastes the claim.
            _cli(board, "block", tid,
                 f"worker did not start: {summary[:200]}",
                 "--kind", "transient")
            return "blocked-failed"
        attempts = int(item.get("attempts") or 1)
        if attempts < int(cfg.get("max_attempts") or 2):
            return "ready-retry"
        _cli(board, "block", tid,
             f"remote offload failed {attempts}x: {summary[:200]}",
             "--kind", "transient")
        return "blocked-failed"
    except Exception as exc:  # noqa: BLE001
        return f"error:{str(exc)[:150]}"


def _collect(state: dict, cfg: dict, *, dry_run: bool = False,
             state_path: Path | None = None) -> list[dict]:
    results = []
    executors = list(cfg.get("executors") or [])
    for host in executors:
        for item in _remote_done(host):
            lease_id = item.get("lease_id")
            if not lease_id:
                continue
            key = f"{item.get('board')}/{item.get('task_id')}"
            rec = state.get(key) or {}
            item["attempts"] = int(rec.get("attempts") or 1)
            for pid in (item.get("worker_pids") or []):
                try:
                    with (BOT / "remote_worker_runs.jsonl").open("a",
                                                                encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "ts": time.time(), "board": item.get("board"),
                            "task_id": item.get("task_id"), "pid": int(pid),
                            "node": host, "lease_id": lease_id,
                        }, separators=(",", ":")) + "\n")
                except Exception:
                    pass
            action = _writeback(item, cfg, dry_run=dry_run)
            results.append({"action": action, "host": host, "key": key,
                            "lease_id": lease_id})
            if action.startswith("skipped") or action in (
                    "done", "blocked-failed", "ready-retry", "would-writeback"):
                if dry_run:
                    continue
                try:
                    _post(cfg["server"], f"/v1/lease/{lease_id}/release", {})
                except Exception:
                    pass
                _remote_cleanup(host, lease_id)
                if action == "ready-retry":
                    rec["status"] = "retry"
                    rec["attempts"] = int(rec.get("attempts") or 1) + 1
                    rec["ts"] = time.time()
                    state[key] = rec
                else:
                    state.pop(key, None)
                _persist(state, state_path)
    return results


def _place(state: dict, cfg: dict, *, boards: list[str] | None = None,
           limit: int | None = None, dry_run: bool = False,
           state_path: Path | None = None) -> list[dict]:
    if boards is None:
        configured = cfg.get("boards") or []
        if configured:
            boards = [str(b) for b in configured]
        else:
            try:
                boards = [str(b) for b in (_read(POLICY, {}) or {}).get("boards") or []]
            except Exception:
                boards = []
    boards = boards[: int(cfg.get("max_boards") or 20)]
    repos = _read(BOARD_REPOS, {}) or {}
    now = time.time()
    out = []
    placements = 0
    local_only = set(cfg.get("local_only_boards") or [])
    for board in boards:
        if placements >= int(cfg.get("max_placements_per_pass") or 3):
            break
        if board in local_only:
            out.append({"action": "local-board", "key": board})
            continue
        task = top_ready(board)
        if not task:
            continue
        key = f"{board}/{task['id']}"
        content = _hash(task.get("title") or "", task.get("body") or "")
        rec = state.get(key) or {}
        if rec.get("content_hash") == content and rec.get("status") == "stale":
            continue
        if _local_cooldown(state, key, cfg, now):
            continue
        if rec.get("status") in ("leased", "running"):
            continue
        allowed, reason = _stale_dispatch_gate(board, task["id"])
        if not allowed:
            state[key] = {"status": "stale", "ts": now,
                          "content_hash": content, "why": reason}
            _persist(state, state_path)
            out.append({"action": "stale", "key": key, "reason": reason})
            continue
        if rec.get("content_hash") == content and rec.get("status") == "retry":
            if int(rec.get("attempts") or 0) >= int(cfg.get("max_attempts") or 2):
                continue
        chain = None
        if fc is not None:
            try:
                chain = fc.chain_for_board(board, task["id"])
            except Exception:
                chain = None
        if chain and chain.get("error"):
            chain = None
        cls = _class_of(board, task["id"])
        tokens = int(cfg.get("answer_tokens") if cls in ANSWER_CLASSES
                     else cfg.get("tokens") or 50000)
        repo = _infer_repo(board, task, repos)
        if cls not in ANSWER_CLASSES and not repo:
            # We cannot guarantee a checkout on another node; keep it local
            # rather than burn tokens in an empty directory.
            state[key] = {"status": "local", "ts": now,
                          "content_hash": content, "why": "no-repo"}
            _persist(state, state_path)
            dispatched = False if dry_run else _dispatch_local(board)
            out.append({"action": "local-no-repo", "key": key,
                        "task_class": cls, "dispatched": dispatched})
            continue
        payload = {
            "board": board, "task_id": task["id"],
            "priority": int(task.get("priority") or 0),
            "tokens": tokens,
            "network": "auto",
            "repo": repo,
            "chain": chain,
            "task": {"title": task.get("title") or "",
                     "body": (task.get("body") or "")[:120000],
                     "assignee": task.get("assignee"),
                     "task_class": cls},
        }
        if dry_run:
            out.append({"action": "would-place", "key": key, "tokens": tokens})
            continue
        resp = _post(cfg["server"], "/v1/lease", payload)
        if resp.get("decision") != "lease":
            out.append({"action": "wait", "key": key,
                        "reason": resp.get("reason")})
            continue
        lease = resp.get("lease") or {}
        node = lease.get("node")
        if not node:
            continue
        if node == (cfg.get("self") or "node-a"):
            _post(cfg["server"], f"/v1/lease/{lease['id']}/release", {})
            state[key] = {"status": "local", "ts": now,
                          "content_hash": content}
            _persist(state, state_path)
            dispatched = False if dry_run else _dispatch_local(board)
            out.append({"action": "local", "key": key, "node": node,
                        "dispatched": dispatched})
            continue
        item = build_item(board, task, lease, cfg, repo)
        if not _profile_available(node, item["profile"], state, cfg, now):
            _post(cfg["server"], f"/v1/lease/{lease['id']}/release", {})
            state[key] = {"status": "local", "ts": now,
                          "content_hash": content, "why": "profile-missing"}
            _persist(state, state_path)
            dispatched = False if dry_run else _dispatch_local(board)
            out.append({"action": "local-no-profile", "key": key, "node": node,
                        "profile": item["profile"], "dispatched": dispatched})
            continue
        item["attempts"] = int(rec.get("attempts") or 0) + 1
        # Hold the card with a claim, not a block: a block creates a failure
        # run the loop guard counts, and it races the local dispatcher.
        try:
            _claim(board, task["id"],
                   int(cfg.get("claim_ttl_s") or
                       int(cfg.get("max_runtime_s") or 5400) + 600))
        except Exception as exc:  # noqa: BLE001
            _post(cfg["server"], f"/v1/lease/{lease['id']}/release", {})
            out.append({"action": "claim-failed", "key": key, "node": node,
                        "error": str(exc)[:150]})
            continue
        if not _push(node, item):
            _reclaim(board, task["id"], "remote push failed")
            _post(cfg["server"], f"/v1/lease/{lease['id']}/release", {})
            out.append({"action": "push-failed", "key": key, "node": node})
            continue
        state[key] = {"status": "leased", "lease_id": lease["id"], "node": node,
                      "ts": now, "content_hash": content,
                      "attempts": item["attempts"], "board": board,
                      "task_id": task["id"]}
        _persist(state, state_path)
        placements += 1
        out.append({"action": "leased", "key": key, "node": node,
                    "lease": lease["id"], "title": (task.get("title") or "")[:70]})
    return out


def _reconcile_orphans(state: dict, cfg: dict, *, state_path: Path | None = None,
                      dry_run: bool = False) -> list[dict]:
    """Clear state entries whose lease is no longer active on the coordinator.

    A previous pass can leave a durable `leased` entry (cancelled lease, a
    coordinator restart, a manual release). Without this, the card is skipped
    forever while the coordinator has no lease for it.
    """
    st = _get(cfg["server"], "/v1/status")
    if "now" not in st:
        return []  # coordinator unreachable: do nothing this pass
    active = {l.get("id") for l in (st.get("leases") or []) if l.get("id")}
    out = []
    for key, rec in list(state.items()):
        if rec.get("status") != "leased":
            continue
        lease_id = rec.get("lease_id")
        if not lease_id or lease_id in active:
            continue
        board, tid = rec.get("board"), rec.get("task_id")
        if board and tid and not dry_run:
            st = task_status(board, tid)
            if st == "blocked" and _blocked_by_lease(board, tid, lease_id):
                try:
                    _unblock(board, tid, "lease ended; will retry")
                except Exception:
                    pass
            elif st == "running":
                _release_to_ready(board, tid, "lease ended; will retry")
            node = rec.get("node")
            if node:
                try:
                    _remote_cleanup(node, lease_id)
                except Exception:
                    pass
        state.pop(key, None)
        _persist(state, state_path)
        out.append({"action": "orphan-cleared", "key": key,
                    "lease_id": lease_id})
    return out


def _reconcile_stale(state: dict, cfg: dict, now: float,
                     state_path: Path | None = None) -> list[dict]:
    out = []
    for key, rec in list(state.items()):
        if rec.get("status") != "leased":
            continue
        age = now - float(rec.get("ts") or 0)
        if age < float(cfg.get("max_runtime_s") or 5400):
            continue
        board, tid = rec.get("board"), rec.get("task_id")
        if not board or not tid:
            state.pop(key, None)
            continue
        status = task_status(board, tid)
        if status == "blocked":
            try:
                _unblock(board, tid, "remote lease expired; retry locally")
            except Exception:
                pass
        elif status == "running":
            _release_to_ready(board, tid, "remote lease expired; retry locally")
        try:
            _post(cfg["server"], f"/v1/lease/{rec.get('lease_id')}/release", {})
        except Exception:
            pass
        state.pop(key, None)
        _persist(state, state_path)
        out.append({"action": "expired", "key": key, "node": rec.get("node")})
    return out


def run_once(cfg: dict | None = None, *, boards: list[str] | None = None,
             limit: int | None = None, dry_run: bool = False,
             collect: bool = True, place: bool = True) -> list[dict]:
    cfg = cfg or load_config()
    BOT.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return [{"action": "busy"}]
        state = _read(STATE, {})
        if not isinstance(state, dict):
            state = {}
        now = time.time()
        results = []
        sp = None if dry_run else STATE
        results += _reconcile_orphans(state, cfg, state_path=sp,
                                      dry_run=dry_run)
        if collect:
            results += _collect(state, cfg, dry_run=dry_run, state_path=sp)
        if place:
            results += _place(state, cfg, boards=boards, limit=limit,
                              dry_run=dry_run, state_path=sp)
        results += _reconcile_stale(state, cfg, now, state_path=sp)
        if not dry_run:
            _write(STATE, state)
        for rec in results:
            rec["ts"] = now
            try:
                with LOG.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, default=str) + "\n")
            except Exception:
                pass
        return results


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        description="Place chain leases and feed idle nodes")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--board", default=None)
    ap.add_argument("--no-collect", action="store_true")
    ap.add_argument("--no-place", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    boards = ([b.strip() for b in args.board.split(",") if b.strip()]
              if args.board else None)
    recs = run_once(boards=boards, limit=args.limit, dry_run=args.dry_run,
                    collect=not args.no_collect, place=not args.no_place)
    if args.json:
        print(json.dumps(recs, indent=1, default=str))
    else:
        for r in recs:
            print(f"{r.get('action'):14} {r.get('key') or r.get('host') or ''} "
                  f"{r.get('node') or r.get('reason') or ''}".rstrip())
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
