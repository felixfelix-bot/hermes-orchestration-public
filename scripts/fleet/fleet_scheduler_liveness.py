#!/usr/bin/env python3
"""fleet_scheduler_liveness.py — alert when fleet-scheduler is down or crash-looping.

The 2026-10-09 incident: a `NameError` (`_card_status`) made every peer
`fleet-scheduler` crash-loop (node-f NRestarts=3121, node-e=3451) while
`systemctl is-active` still read "active" between restarts, so no existing check
fired. This watches the RESTART COUNTER, not just is-active.

Pure `assess()` is unit-tested. A single flat state file holds the previous
counter (per node). SILENT when healthy; prints only when critical, and exits
non-zero so a cron/alert wrapper escalates (registered as a no_agent cron whose
stdout is delivered verbatim, so an unconditional print would page every tick).

Usage: fleet_scheduler_liveness.py [--json] [--unit fleet-scheduler.service]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
STATE = HERMES / "bot" / "fleet_scheduler_liveness.json"


def assess(active: str, restarts: int, prev: int | None) -> tuple[str, str]:
    """Return (status, detail) where status is ok|critical."""
    if active != "active":
        return "critical", f"fleet-scheduler is {active or 'unknown'}"
    if prev is not None and restarts > prev:
        return "critical", (f"fleet-scheduler crash-looping "
                            f"(NRestarts {prev}->{restarts})")
    return "ok", f"active, NRestarts={restarts}"


def _read(p: Path, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:  # noqa: BLE001
        return d


def _write(p: Path, v) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(json.dumps(v, indent=1))
    tmp.replace(p)


def _systemctl(*args: str) -> str:
    try:
        return subprocess.run(["systemctl", "--user", *args],
                              capture_output=True, text=True, timeout=15
                              ).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--unit", default="fleet-scheduler.service")
    args = ap.parse_args(argv)

    active = _systemctl("is-active", args.unit) or "unknown"
    raw = _systemctl("show", args.unit, "-p", "NRestarts", "--value")
    try:
        restarts = int(raw or 0)
    except ValueError:
        restarts = 0

    prev = (_read(STATE, {}) or {}).get("restarts")
    status, msg = assess(active, restarts, prev)
    _write(STATE, {"restarts": restarts, "ts": int(time.time()),
                   "status": status, "node": os.uname().nodename})

    out = {"status": status, "detail": msg, "restarts": restarts,
           "active": active}
    # Silent when healthy. This is registered as a no_agent cron whose stdout is
    # delivered VERBATIM to the operator channel, so an unconditional print sends
    # a status line every tick (2026-10-09: */10 -> 144 msgs/day of noise). Print
    # only when there is something to report; `--json` is an explicit operator
    # request and always prints.
    if args.json:
        print(json.dumps(out))
    elif status == "critical":
        print(f"[fleet-scheduler-liveness] {status}: {msg}")
    return 2 if status == "critical" else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
