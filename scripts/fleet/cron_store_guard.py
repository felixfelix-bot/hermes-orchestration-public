#!/usr/bin/env python3
"""cron_store_guard.py — stranded profile-store watchdog (card t_e2f5577b).

Only the cron store of the home the gateway runs with (``cron_hermes_home`` in
the fleet inventory: ``~/.hermes`` everywhere except node-a, where it is the
manager PROFILE home) has a scheduler tick. Profile-scoped stores
(``~/.hermes/profiles/<p>/cron/jobs.json``) have NO ticker: a job registered
there sits "scheduled" with a frozen ``next_run_at`` forever. Two such dead
letters (worker-admin comp-gov 3h, worker-node-b rp5-shadow-health-check 11 days)
were invisible in 2026-09-25 until unified-system-alert flagged a downstream
symptom — the cron tool itself reported nothing, because the tools audited a
different store (see cron_agent_guard.py, same card).

Contract (mirrors cron_script_guard.py)
---------------------------------------
* Empty stdout == healthy (the no_agent silent contract): nothing is printed
  when no profile store holds an ENABLED job.
* Every finding is human-readable, multi-line, and printed for
  ``deliver=origin`` cron delivery, with the frozen ``next_run_at`` as
  evidence of how long the job has been a dead letter.
* Always exit 0: a non-zero exit is itself delivered verbatim as a cron
  failure.

Live-store exemption
--------------------
On node-a the ticked store IS a profile store (``profiles/manager``), so
exemption is by resolved path, never by directory shape. Resolution order:
``CRON_STORE_GUARD_LIVE`` (explicit, tests) → the ``--jobs`` path in the
deployed ``cron-governance.service`` (rendered per host by role 46 from
``{{ cron_hermes_home }}``) → ``$HERMES_HOME/cron/jobs.json`` (gateway /
ensure_cron semantics) → ``~/.hermes/cron/jobs.json`` (the [all:vars]
default-home host model).

Env overrides (tests): CRON_STORE_GUARD_ROOT, CRON_STORE_GUARD_LIVE,
CRON_STORE_GUARD_UNIT.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

HOME = Path(os.path.expanduser("~"))


def hermes_root() -> Path:
    """The tree that holds the profile stores — always the real ~/.hermes,
    independent of a profile-scoped $HERMES_HOME in agent sessions."""
    env = (os.environ.get("CRON_STORE_GUARD_ROOT") or "").strip()
    return Path(env).expanduser() if env else HOME / ".hermes"


ROOT = hermes_root()


def deployed_live_store(unit_path: Path | None = None) -> Path | None:
    """The ``--jobs`` path from the deployed cron-governance unit — the per-host
    truth role 46 renders from ``{{ cron_hermes_home }}``. Reading it keeps a
    manual run on a divergent host (node-a) from flagging its live manager
    store as stranded."""
    p = unit_path or HOME / ".config" / "systemd" / "user" / "cron-governance.service"
    try:
        text = p.read_text()
    except OSError:
        return None
    m = re.search(r"--jobs\s+(\S+)", text)
    if not m:
        return None
    return Path(m.group(1).replace("%h", str(HOME))).expanduser()


def live_store() -> Path:
    env = (os.environ.get("CRON_STORE_GUARD_LIVE") or "").strip()
    if env:
        return Path(env).expanduser()
    unit = (os.environ.get("CRON_STORE_GUARD_UNIT") or "").strip()
    from_unit = deployed_live_store(Path(unit).expanduser() if unit else None)
    if from_unit is not None:
        return from_unit
    env = (os.environ.get("HERMES_HOME") or "").strip()
    home = Path(env).expanduser() if env else HOME / ".hermes"
    return home / "cron" / "jobs.json"


def profile_stores(root: Path = ROOT):
    """Every profile-scoped cron store under the root, sorted by name."""
    profiles = root / "profiles"
    if not profiles.is_dir():
        return []
    return sorted(p / "cron" / "jobs.json" for p in profiles.iterdir()
                  if p.is_dir() and (p / "cron" / "jobs.json").is_file())


def load_jobs(path: Path) -> list:
    try:
        data = json.loads(path.read_text())
    except Exception:
        return []
    jobs = data if isinstance(data, list) else data.get("jobs", [])
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    return jobs or []


def _overdue(next_run_at, now: datetime | None = None) -> str:
    """Human staleness of a frozen next_run_at ('11d', '3h', ...) or ''."""
    if not next_run_at:
        return ""
    try:
        then = datetime.fromisoformat(str(next_run_at).replace("Z", "+00:00"))
    except ValueError:
        return ""
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    secs = (now - then).total_seconds()
    if secs <= 0:
        return ""
    days, rem = divmod(int(secs), 86400)
    hours = rem // 3600
    return f"{days}d" if days else f"{hours}h"


def findings(root: Path = ROOT, live: Path | None = None) -> list[dict]:
    live = live_store() if live is None else live
    out = []
    for store in profile_stores(root):
        if store == live:
            continue  # the store the scheduler actually ticks (node-a model)
        for j in load_jobs(store):
            if not j.get("enabled", True):
                continue
            overdue = _overdue(j.get("next_run_at"))
            sch = j.get("schedule")
            schedule = ((sch.get("display") if isinstance(sch, dict) else sch)
                        or j.get("schedule_display"))
            out.append({
                "job": j.get("name") or j.get("id") or "?",
                "id": j.get("id", "?"),
                "profile": store.parent.parent.name,
                "store": str(store),
                "schedule": schedule,
                "deliver": j.get("deliver"),
                "state": j.get("state"),
                "next_run_at": j.get("next_run_at"),
                "overdue": overdue,
            })
    return out


def render(items: list[dict]) -> str:
    if not items:
        return ""
    lines = [f"⚠️ CRON-STORE: {len(items)} enabled cron job(s) are stranded in profile "
             "stores no scheduler ever ticks — they will never fire"]
    for it in items:
        when = f", next_run_at frozen {it['overdue']} ago" if it["overdue"] else ""
        lines.append(f"  • {it['job']} ({it['id']}, {it['schedule']}, deliver={it['deliver']}"
                     f", state={it['state']})")
        lines.append(f"    store: {it['store']}{when}")
    lines.append("  fix: re-register in the ticked store — ensure_cron.py --hermes-home "
                 "<cron_hermes_home> — or pause the job (agent crons must be allowlisted).")
    return "\n".join(lines)


def main() -> int:
    # Empty stdout == healthy: print NOTHING (not even a blank line) when
    # there are no findings — a deliver=origin job must not ping the operator
    # with an empty message every tick.
    out = render(findings())
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
