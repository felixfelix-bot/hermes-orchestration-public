#!/usr/bin/env python3
"""Per-session spend cap for the z.ai router.

The burn incident on 2026-10-29 showed existing cards being claimed and
re-run hundreds of times. The claim guard bounds the retry loop, but a single
long worker session can still spend far more than one card should. This module
is the last line of defence: before the router dials a provider, it sums the
session's metered spend over a rolling window and refuses further calls once
the cap is reached.

Only worker-originated sessions are enforced by default:

  * ``fleet:<node>:<task_id>:<lease>``  — fleet/coordinator workers
  * ``kanban:<board>:<task_id>``        — gateway-launched workers

Interactive/manager sessions, reviewer sessions and LAN-share clients keep
their existing behaviour. The check is fail-open: a missing DB, a locked DB or
an unexpected error must never stop a request.

Policy file (config-as-code, installed by role 29):
  state/fleet/session_budget.json

CLI:
  session_budget.py check --session fleet:node-f:t_1:lease-1 [--json]
  session_budget.py status [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
DEFAULT_DB = HERMES / "bot" / "zai_usage.db"
DEFAULT_POLICY = HERMES / "bot" / "session_budget.json"

DEFAULTS: dict = {
    "enabled": True,
    # A rolling window, not a calendar day: a retry loop cannot wait for midnight.
    "window_hours": 24.0,
    # $2 is ~5M premium tokens or ~29M flash tokens; enough for one card,
    # far below the 235-307-claim loops that produced the 2026-10-29 burn.
    "max_usd": 2.0,
    "enforce_prefixes": ["fleet:", "kanban:"],
    "exempt_prefixes": [
        "tier/review-",
        "review:",
        "lanshare:",
        "manager:",
    ],
    "retry_after_s": 60,
    "status_code": 402,
    # A reclaim/new lease must not reset the card's budget: aggregate the
    # task-scoped fleet:/kanban: sessions, not just the exact lease id.
    "aggregate_task": True,
}


def _policy_candidates() -> list[Path]:
    out = []
    env = os.environ.get("HERMES_SESSION_BUDGET")
    if env:
        out.append(Path(env))
    out.append(DEFAULT_POLICY)
    out.append(HERMES / "state" / "fleet" / "session_budget.json")
    return out


def load_policy(path: str | Path | None = None) -> dict:
    """Load the budget policy. Unknown/invalid values fall back to DEFAULTS."""
    data: dict = {}
    candidates = [Path(path)] if path else _policy_candidates()
    for candidate in candidates:
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
                break
        except Exception:
            continue
    pol = dict(DEFAULTS)
    pol.update({k: v for k, v in data.items() if k in DEFAULTS})
    try:
        pol["window_hours"] = max(0.1, float(pol["window_hours"]))
    except (TypeError, ValueError):
        pol["window_hours"] = DEFAULTS["window_hours"]
    try:
        pol["max_usd"] = float(pol["max_usd"])
    except (TypeError, ValueError):
        pol["max_usd"] = DEFAULTS["max_usd"]
    for key in ("enforce_prefixes", "exempt_prefixes"):
        val = pol.get(key)
        if not isinstance(val, list):
            pol[key] = list(DEFAULTS[key])
        else:
            pol[key] = [str(x) for x in val if str(x)]
    try:
        pol["retry_after_s"] = max(1, int(pol["retry_after_s"]))
    except (TypeError, ValueError):
        pol["retry_after_s"] = DEFAULTS["retry_after_s"]
    try:
        pol["status_code"] = int(pol["status_code"])
    except (TypeError, ValueError):
        pol["status_code"] = DEFAULTS["status_code"]
    pol["enabled"] = bool(pol.get("enabled", True))
    pol["aggregate_task"] = bool(pol.get("aggregate_task", True))
    return pol


def _prefix_match(session_id: str, prefixes: list[str]) -> bool:
    low = session_id.lower()
    return any(low.startswith(str(p).lower()) for p in prefixes)


def budget_key(session_id: str) -> str:
    """Collapse a worker session id to the card-scoped budget key.

    ``fleet:<node>:<task>:<lease>`` -> ``fleet:<task>``
    ``kanban:<board>:<task>``      -> unchanged

    Non-worker sessions are returned unchanged; they are not enforced anyway.
    """
    sid = str(session_id or "")
    if sid.startswith("fleet:"):
        parts = sid.split(":")
        if len(parts) >= 4 and parts[2]:
            return f"fleet:{parts[2]}"
    return sid


def spent_usd(session_id: str, db_path: str | Path | None = None,
              since_ts: float | None = None, aggregate_task: bool = False,
              task_id: str | None = None) -> float:
    """Metered spend for a session (or card) since an epoch timestamp.

    ``task_id`` is the authoritative card key when the proxy could extract it
    from the worker prompt or ``X-Hermes-Task`` header. Without it we fall back
    to the session id, then to task-scoped ``fleet:`` aggregation.
    """
    db = Path(db_path or DEFAULT_DB)
    if not db.exists():
        return 0.0
    if not session_id and not task_id:
        return 0.0
    since = float(since_ts or 0.0)
    key = budget_key(session_id)
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2.0)
        try:
            if task_id:
                row = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0) FROM api_calls "
                    "WHERE task_id=? AND ts>=? AND cost_usd>0",
                    (task_id, since),
                ).fetchone()
                return float((row or [0])[0] or 0.0)
            if aggregate_task and key != session_id and key.startswith("fleet:"):
                # Narrow with LIKE, then parse exact keys in Python so task ids
                # containing SQL wildcard characters cannot collide.
                rows = conn.execute(
                    "SELECT session_id, cost_usd FROM api_calls "
                    "WHERE ts>=? AND cost_usd>0 AND session_id LIKE 'fleet:%'",
                    (since,),
                ).fetchall()
                return float(sum(float(cost or 0.0) for sid, cost in rows
                                 if budget_key(str(sid)) == key))
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM api_calls "
                "WHERE session_id=? AND ts>=? AND cost_usd>0",
                (session_id, since),
            ).fetchone()
        finally:
            conn.close()
        return float((row or [0])[0] or 0.0)
    except Exception:
        return 0.0


def check_session_budget(session_id: str | None,
                         db_path: str | Path | None = None,
                         policy: dict | None = None,
                         now: float | None = None,
                         task_id: str | None = None) -> dict:
    """Return an enforcement verdict for one request's session/card.

    A ``task_id`` extracted from the worker prompt wins over the session
    prefix: gateway workers use their own agent session id, so the card tag is
    the only durable attribution signal.
    """
    pol = policy or load_policy()
    sid = str(session_id or "")
    card = str(task_id or "").strip()
    verdict = {
        "allowed": True,
        "enforced": False,
        "session_id": sid,
        "task_id": card or None,
        "spent_usd": 0.0,
        "cap_usd": pol.get("max_usd"),
        "window_hours": pol.get("window_hours"),
        "remaining_usd": pol.get("max_usd"),
        "budget_key": f"card:{card}" if card else budget_key(sid),
        "reason": "disabled",
    }
    if not pol.get("enabled"):
        return verdict
    if not sid and not card:
        verdict["reason"] = "no_session"
        return verdict
    if not card and not _prefix_match(sid, pol.get("enforce_prefixes") or []):
        verdict["reason"] = "not_enforced"
        return verdict
    if _prefix_match(sid, pol.get("exempt_prefixes") or []):
        verdict["reason"] = "exempt"
        return verdict
    try:
        cap = float(pol.get("max_usd"))
    except (TypeError, ValueError):
        return verdict
    if cap <= 0:
        verdict["reason"] = "cap_disabled"
        return verdict
    now = time.time() if now is None else float(now)
    since = now - float(pol.get("window_hours")) * 3600.0
    spent = spent_usd(sid, db_path=db_path, since_ts=since,
                      aggregate_task=bool(pol.get("aggregate_task")),
                      task_id=card or None)
    verdict.update({
        "enforced": True,
        "budget_key": f"card:{card}" if card else budget_key(sid),
        "spent_usd": round(spent, 6),
        "cap_usd": cap,
        "remaining_usd": round(max(0.0, cap - spent), 6),
    })
    if spent >= cap:
        verdict["allowed"] = False
        verdict["reason"] = "session_budget_exhausted"
        verdict["retry_after_s"] = pol.get("retry_after_s")
        verdict["status_code"] = pol.get("status_code")
    else:
        verdict["reason"] = "within_budget"
    return verdict


def cmd_check(args) -> int:
    verdict = check_session_budget(args.session, db_path=args.db)
    if args.json:
        print(json.dumps(verdict, indent=1, sort_keys=True))
    else:
        state = "ALLOW" if verdict["allowed"] else "DENY"
        print(f"{state} session={verdict['session_id']} "
              f"spent=${verdict['spent_usd']:.4f}/${verdict['cap_usd']} "
              f"window={verdict['window_hours']}h reason={verdict['reason']}")
    return 0 if verdict["allowed"] else 1


def cmd_status(args) -> int:
    pol = load_policy(args.policy)
    out = {"policy": pol, "db": str(args.db or DEFAULT_DB),
           "db_exists": Path(args.db or DEFAULT_DB).exists()}
    if args.json:
        print(json.dumps(out, indent=1, sort_keys=True))
    else:
        print(f"enabled={pol['enabled']} cap=${pol['max_usd']} "
              f"window={pol['window_hours']}h "
              f"enforce={pol['enforce_prefixes']}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("--session", required=True)
    c.add_argument("--db", default=None)
    c.add_argument("--policy", default=None)
    c.add_argument("--json", action="store_true")
    c.set_defaults(fn=cmd_check)
    s = sub.add_parser("status")
    s.add_argument("--policy", default=None)
    s.add_argument("--db", default=None)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)
    args = ap.parse_args(argv)
    if getattr(args, "policy", None):
        os.environ["HERMES_SESSION_BUDGET"] = args.policy
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
