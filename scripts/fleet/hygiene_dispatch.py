#!/usr/bin/env python3
"""hygiene_dispatch.py — nightly hygiene dispatcher (ADR-003/004, §34).

Replaces N separate hygiene cron jobs with ONE dispatcher that:
  * spreads its steps across a night window (so the fleet isn't hit at once),
  * runs each step only when it is **due** (a per-step interval has elapsed),
  * **skips** when resource pressure is high (the smart dispatcher decides), and
  * records last-run state so reruns are idempotent.

The step list is data; each step is a shell command. Pure-stdlib scheduling
logic is separated from execution for testability.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

STATE_PATH = Path.home() / ".hermes" / "bot" / "hygiene_dispatch_state.json"

# name -> (interval_hours, command, weight_minutes)
# weight staggers start times across the night (01:00 + offset).
DEFAULT_STEPS: dict[str, dict] = {
    "session-hygiene":        {"interval_h": 24, "offset_min": 0,   "cmd": "session-hygiene.sh"},
    "worker-hygiene":         {"interval_h": 24, "offset_min": 15,  "cmd": "worker-hygiene.sh"},
    "state-canary":           {"interval_h": 24, "offset_min": 30,  "cmd": "state-canary.sh"},
    "task-reaper":            {"interval_h": 24, "offset_min": 45,  "cmd": "task-reaper.sh"},
    "memory-watchdog":        {"interval_h": 24, "offset_min": 60,  "cmd": "memory-watchdog.sh"},
    "hermes-state-retention": {"interval_h": 24, "offset_min": 75,  "cmd": "hermes-state-retention.sh"},
    "ctx-archive-sweep":      {"interval_h": 24, "offset_min": 90,  "cmd": "ctx-archive-sweep.sh"},
    "ctx-stale-reminder":     {"interval_h": 24, "offset_min": 105, "cmd": "ctx-stale-reminder.sh"},
    "secret-sweep":           {"interval_h": 24, "offset_min": 120, "cmd": "secret_sweep.sh"},
    "disk-cleanup-watchdog":  {"interval_h": 24, "offset_min": 180, "cmd": "disk-cleanup-watchdog.sh"},
}


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _save(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=1))
    except Exception:
        pass


def due_steps(steps: dict, state: dict, now: float, *, window_start: float) -> list[str]:
    """Return step names that are due now.

    A step is due when (a) we are past its offset within the night window and
    (b) its interval has elapsed since the last run (or it never ran).
    """
    out = []
    for name, spec in steps.items():
        elapsed = now - window_start
        if elapsed < spec.get("offset_min", 0) * 60:
            continue
        last = float(state.get(name, {}).get("last_run", 0) or 0)
        # never-run (last==0) is always due (past its offset); otherwise the
        # interval must have elapsed.
        if last <= 0 or (now - last) >= spec.get("interval_h", 24) * 3600:
            out.append(name)
    return out


def pressure_ok(*, pressure_mod=None) -> bool:
    """False when the local resource pressure is high (best-effort)."""
    try:
        mod = pressure_mod
        if mod is None:
            sys.path.insert(0, str(Path.home() / ".hermes" / "scripts"))
            import pressure as mod  # type: ignore
        fn = getattr(mod, "evaluate", None)
        if fn is None:
            return True
        verdict = fn()
        if isinstance(verdict, dict):
            return str(verdict.get("level", "ok")).lower() not in ("high", "critical", "red")
        return True
    except Exception:
        return True


def run(*, window_start: float, now: float | None = None,
        steps: dict | None = None, state_path: Path | None = None,
        dry_run: bool = False, pressure_mod=None) -> dict:
    now = now if now is not None else time.time()
    steps = steps or DEFAULT_STEPS
    state_path = state_path or STATE_PATH
    state = _load(state_path)

    if not pressure_ok(pressure_mod=pressure_mod):
        return {"skipped": "pressure", "ran": [], "due": []}

    due = due_steps(steps, state, now, window_start=window_start)
    ran = []
    for name in due:
        spec = steps[name]
        if dry_run:
            ran.append({"step": name, "dry_run": True})
            continue
        try:
            proc = subprocess.run(
                ["bash", spec["cmd"]], capture_output=True, text=True, timeout=3600)
            ok = proc.returncode == 0
        except Exception as e:  # noqa: BLE001
            ok = False
            proc = type("P", (), {"returncode": -1, "stderr": str(e)})()
        state[name] = {"last_run": now, "ok": ok,
                       "code": getattr(proc, "returncode", None)}
        ran.append({"step": name, "ok": ok})
    _save(state_path, state)
    return {"due": due, "ran": ran}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--window-start-hour", type=int, default=1,
                    help="hour-of-day the night window begins (default 01:00)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--now", type=float, default=None)
    args = ap.parse_args()

    now = args.now if args.now is not None else time.time()
    lt = time.localtime(now)
    window_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                args.window_start_hour, 0, 0, 0, 0, -1))
    print(json.dumps(run(window_start=window_start, now=now, dry_run=args.dry_run),
                     indent=2))


if __name__ == "__main__":
    main()
