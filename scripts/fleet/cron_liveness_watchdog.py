#!/usr/bin/env python3
"""cron_liveness_watchdog.py — alert when a cron execution is claimed but never
started, or its worker process died.

2026-10-06: a one-shot job was "claimed at 10:06:32 and never executed" — it was
really queued behind a serial catch-up backlog (claim is stamped at submit, the
work starts only when a pool slot frees). That delay is invisible until a
watchdog looks for it. This reads <profile>/cron/executions.db and reports:

  * CLAIMED rows whose ``started_at`` is NULL older than --max-claim-age
  * RUNNING rows whose ``pid`` is no longer alive

Never raises. ``--quiet`` prints nothing when healthy (for cron delivery);
``--alert`` posts to the operator via scripts/fleet/operator_alert.py.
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

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
DEFAULT_DB = HERMES / "profiles" / "manager" / "cron" / "executions.db"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:  # noqa: BLE001
        return True


def _age_s(ts: str | None, now: float) -> float:
    if not ts:
        return 0.0
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S"):
        try:
            from datetime import datetime

            return now - datetime.strptime(ts, fmt).timestamp()
        except Exception:  # noqa: BLE001
            continue
    return 0.0


def evaluate(db_path: Path, *, max_claim_age_s: float = 300.0, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    findings: list[dict] = []
    if not Path(db_path).exists():
        return findings
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except Exception:  # noqa: BLE001
        return findings
    try:
        rows = conn.execute(
            "SELECT id, job_id, status, pid, claimed_at, started_at FROM executions "
            "WHERE status IN ('claimed','running')"
        ).fetchall()
    except Exception:  # noqa: BLE001
        conn.close()
        return findings
    conn.close()
    for _id, job_id, status, pid, claimed, started in rows:
        if status == "claimed" and not started:
            age = _age_s(claimed, now)
            if age >= max_claim_age_s:
                findings.append({
                    "severity": "warn",
                    "key": "claimed_not_started",
                    "message": f"job {job_id} claimed {int(age)}s ago, not started (exec {str(_id)[:8]})",
                })
        elif status == "running" and pid and not _pid_alive(int(pid)):
            findings.append({
                "severity": "warn",
                "key": "dead_run",
                "message": f"job {job_id} running as dead pid {pid} (exec {str(_id)[:8]})",
            })
    return findings


def _alert(findings: list[dict]) -> None:
    if not findings:
        return
    here = Path(__file__).resolve().parent
    helper = None
    for cand in (here / "operator_alert.py", HERMES / "scripts" / "operator_alert.py"):
        if cand.exists():
            helper = cand
            break
    if helper is None:
        return
    text = "; ".join(f["message"] for f in findings)
    try:
        subprocess.run(
            [sys.executable, str(helper), "--topic", "cron-liveness",
             "--text", f"{os.uname().nodename}: {text[:900]}", "--cooldown", "1800"],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--max-claim-age", type=float, default=300.0)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--alert", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv if argv is not None else sys.argv[1:])

    findings = evaluate(Path(os.path.expanduser(args.db)), max_claim_age_s=args.max_claim_age)
    if args.alert:
        _alert(findings)
    if args.json:
        print(json.dumps({"findings": findings}, indent=2))
        return 0
    for f in findings:
        print(f"[{f['severity'].upper()}] {f['key']}: {f['message']}")
    if not findings and not args.quiet:
        print("cron-liveness: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
