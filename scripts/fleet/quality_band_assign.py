#!/usr/bin/env python3
"""quality_band_assign — give every ready card a task-type band model.

Runs before the local dispatcher spawns a board. It never clobbers a manual
`model_override`; it only sets a model when the card has none, or when the
override was one this tool previously set and the band has changed.

Usage:
  quality_band_assign.py --apply [--boards a,b] [--limit 20] [--json]
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
KANBAN = HERMES / "kanban" / "boards"
POLICY = HERMES / "scripts" / "config" / "dispatch_policy.json"
APPLIED = BOT / "quality_band_applied.json"
LOG = BOT / "quality_band_assign.jsonl"
LOCK = BOT / ".quality_band_assign.lock"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))

for _p in (HERE, HERE.parent / "engine" / "src", BOT / "src", BOT):
    if str(_p) not in sys.path and _p.exists():
        sys.path.insert(0, str(_p))
try:
    import quality_bands as qb  # type: ignore
except Exception:  # pragma: no cover
    qb = None
try:
    import task_capabilities as tc  # type: ignore
except Exception:  # pragma: no cover
    tc = None

_PRICE_CACHE: dict[str, float] = {}


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _write(path: Path, value) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, sort_keys=True))
    tmp.replace(p)


def _append(rec: dict) -> None:
    try:
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":"), default=str) + "\n")
    except Exception:
        pass


def _boards(arg: str | None) -> list[str]:
    if arg:
        # The dispatcher passes a space-separated list; CLI users often pass
        # commas. Accept both.
        return [b for b in arg.replace(",", " ").split() if b]
    try:
        data = json.loads(POLICY.read_text())
        return [str(b) for b in (data.get("boards") or [])]
    except Exception:
        return []


def _classification(board: str, task_id: str) -> dict:
    p = BOT / "classifications.db"
    if not p.exists():
        return {}
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        row = con.execute(
            "SELECT task_class, risk, review_required, priority, raw_priority "
            "FROM task_classifications WHERE board=? AND task_id=? "
            "AND status='ok' ORDER BY classified_at DESC LIMIT 1",
            (board, task_id)).fetchone()
        con.close()
        return dict(row) if row else {}
    except Exception:
        return {}


def _ready(board: str, limit: int) -> list[dict]:
    db = KANBAN / board / "kanban.db"
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id, priority, urgency, model_override, title, body "
            "FROM tasks WHERE status='ready' "
            "ORDER BY priority DESC, created_at ASC LIMIT ?",
            (max(1, int(limit)),)).fetchall()
        con.close()
        return [dict(r) for r in rows]
    except Exception:
        return []


def _prices(models: list[str]) -> dict[str, float]:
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


def _claim_kev(key: str, model: str, res: dict) -> None:
    """Record the model in Kev's applied-state so Kev may refine it later.

    Every Ready override is policy-owned now. The state is audit/ownership, not
    a manual-pin protection.
    """
    p = BOT / "kev_applied_models.json"
    data = _read(p, {})
    if not isinstance(data, dict):
        data = {}
    data[key] = {"model": model, "applied_at": time.time(),
                 "band": res.get("band"), "source": res.get("source")}
    _write(p, data)


def _set_model(board: str, task_id: str, model: str) -> None:
    proc = subprocess.run(
        [str(HERMES_BIN), "kanban", "--board", board, "set-model",
         task_id, model],
        capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(
            f"set-model {board}/{task_id}={model} rc={proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '')[:300]}")


def _resolve(board: str, card: dict, cls: str, risk, review: bool,
             override: str | None) -> dict:
    base = qb.resolve_candidates(
        cls, priority=card.get("priority"), urgency=card.get("urgency"),
        risk=risk, review_required=review)
    prices = _prices(list(base.get("models") or []))
    return qb.resolve_model(
        cls, priority=card.get("priority"), urgency=card.get("urgency"),
        risk=risk, review_required=review,
        override=override, prices=prices)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--boards", default=None)
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    if qb is None:
        print("quality_bands unavailable; nothing to do", file=sys.stderr)
        return 0
    BOT.mkdir(parents=True, exist_ok=True)
    lock = LOCK.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another quality_band_assign run is active; skipping")
        return 0

    applied = _read(APPLIED, {})
    kev_state = _read(BOT / "kev_applied_models.json", {})
    results = []
    for board in _boards(args.boards):
        for card in _ready(board, args.limit):
            key = f"{board}/{card['id']}"
            meta = _classification(board, card["id"])
            cls = str(meta.get("task_class") or "coding")
            risk = meta.get("risk")
            review = bool(meta.get("review_required"))
            override = str(card.get("model_override") or "")
            prev = applied.get(key) or {}
            # Kev owns the model choice once it has set it. The assigner is a
            # pre-dispatch fallback for missing/manual cards, not a second
            # policy that fights Kev every 2 minutes.
            if override and (kev_state.get(key) or {}).get("model") == override:
                results.append({"board": board, "task_id": card["id"],
                                "action": "noop", "model": override,
                                "reason": "kev-owned"})
                continue
            try:
                res = _resolve(board, card, cls, risk, review,
                               override or None)
            except Exception as exc:  # pragma: no cover
                results.append({"board": board, "task_id": card["id"],
                                "action": "error", "reason": str(exc)[:300]})
                continue
            model = res.get("model")
            if not model:
                results.append({"board": board, "task_id": card["id"],
                                "action": "skip", "reason": "no_eligible_model",
                                "band": res.get("band")})
                continue
            if override == model:
                # Keep the shared Kev state in sync for models this assigner
                # already owns, so Kev can refine them on its next pass.
                if prev.get("model") == model:
                    _claim_kev(key, model, res)
                results.append({"board": board, "task_id": card["id"],
                                "action": "noop", "model": model,
                                "band": res.get("band")})
                continue
            action = "would-set"
            if args.apply:
                try:
                    _set_model(board, card["id"], model)
                    action = "set"
                    applied[key] = {"model": model, "applied_at": time.time(),
                                    "band": res.get("band"),
                                    "source": res.get("source")}
                    _write(APPLIED, applied)
                    _claim_kev(key, model, res)
                except Exception as exc:
                    action = "error"
                    results.append({"board": board, "task_id": card["id"],
                                    "action": action, "reason": str(exc)[:300],
                                    "model": model})
                    continue
            rec = {"ts": time.time(), "board": board, "task_id": card["id"],
                   "action": action, "from": override or None, "to": model,
                   "band": res.get("band"), "source": res.get("source"),
                   "class": cls, "priority": card.get("priority"),
                   "urgency": card.get("urgency")}
            _append(rec)
            results.append(rec)
    if args.json:
        print(json.dumps(results, indent=1))
    else:
        for r in results:
            print(f"{r.get('action'):10s} {r.get('board')}/{r.get('task_id')} "
                  f"band={r.get('band')} {r.get('from')} -> {r.get('to')} "
                  f"{r.get('reason') or ''}".rstrip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
