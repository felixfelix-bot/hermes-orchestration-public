#!/usr/bin/env python3
"""monitor_hygiene_check.py — the monitors-of-monitors invariant check (F7).

PLAN: docs/PLAN-router-monitor-integrity-2026-09-27.md §3/§4 (Layer 1).
Registry: state/fleet/monitor_registry.json (the declarative list of monitors we
*expect* to exist — installed by roles/52-monitor-integrity).

Why this exists: on 2026-09-27 six monitors were dark and **nobody saw it die**.
``Pricing health monitor`` had 15 recorded runs and 0 completions with
``deliver=local``; ``kalman-retune`` 3/0; ``provider-funded-watch``,
``deepseek-pricing-watch`` and ``cheap-provider-hunt`` had zero executions; and
``funding_price_watch`` was green only because its single sensor could not fire.
Every one of those is expressible as an invariant over (registry × executions).

Invariants (each stated so it can be FALSE):
  (a) deliver-local  — a *monitor* whose delivery target is local: no reader.
  (b) stale          — a verified, active monitor whose newest recorded run is
                       older than 3x its cadence (a monitor that stopped firing).
  (c) no-fixture     — a monitor in the registry with no fixture path: an alarm
                       with no seeded regression proving it can fire (PLAN §2.4).
  (d) all-failed     — a verified, active monitor with >= MIN_RUNS finished runs
                       and not one of them ``completed`` (all dark, always).
                       EXCLUDES the meta-monitor itself: its non-zero exit is how
                       it reports a finding, which the scheduler records as
                       ``failed``; counting those as darkness is a self-latch.
  (e) never-ran      — a verified, active monitor with zero recorded executions.

Deliberate exemptions (so the check reports facts, not noise):
  * ``disposition: retired`` rows are exempt — a retired monitor is gone on
    purpose and its row records WHY.
  * rows with ``verified_live: false`` are exempt from (b)/(d)/(e), and from the
    store-side ``not-registered`` check: their live state has not been reconciled
    by the registry owner yet. They stay visible as Layer-3 debt instead of
    producing a permanent red.
  * advisory ``policy_violation`` rows (local delivery on a state-only job) are
    printed only with ``--advisory`` so the default run stays silent when clean.

Read-only by contract: this script opens the registry and the executions DB
``mode=ro`` and never writes (tests/test_monitor_hygiene.py::test_check_is_read_only).

Silent + exit 0 when clean; exit 1 with one short operator-readable line per
violation. Zero tokens — it is installed as a ``no_agent`` script cron.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_DB = Path(os.path.expanduser(
    "~/.hermes/profiles/manager/cron/executions.db"))


def default_registry() -> Path:
    """Where the registry lives for a script installed OUTSIDE the repo.

    The cron copy of this script runs from the cron home's ``scripts`` dir (the
    scheduler resolves a job's ``script:`` there), so ``REPO_ROOT`` is not the
    repo. Resolution order: ``$MONITOR_REGISTRY``, the repo this file sits in,
    the standard primary-clone paths. First existing wins; the repo path is
    returned as a last resort so the error message names a real expectation.
    """
    repo_path = REPO_ROOT / "state" / "fleet" / "monitor_registry.json"
    candidates = []
    env = os.environ.get("MONITOR_REGISTRY")
    if env:
        candidates.append(Path(env).expanduser())
    candidates += [
        repo_path,
        Path.home() / "hermes-orchestration" / "state" / "fleet" / "monitor_registry.json",
        Path("/root/hermes-orchestration/state/fleet/monitor_registry.json"),
    ]
    for c in candidates:
        if c.exists():
            return c
    return repo_path


DEFAULT_REGISTRY = default_registry()

DEFAULT_JOBS = Path(os.path.expanduser(
    "~/.hermes/profiles/manager/cron/jobs.json"))

MIN_RUNS = 3          # all-failed needs a history, not one bad night
STALE_MULTIPLIER = 3  # 3x cadence = a monitor that has stopped firing

FINISHED_STATUSES = ("completed", "failed")

# The META-MONITOR (this checker) reports a finding by exiting non-zero, and the
# scheduler records that exit as status=failed. Invariant (d) must therefore NOT
# read the meta-monitor's own failed rows as "the monitor is dark": that is a
# self-latching loop (its alarm is recorded as darkness, which re-fires the
# alarm forever). Its liveness stays covered by (b) stale / (e) never-ran and by
# scripts/fleet/cron_liveness_watchdog.py.
META_SCRIPTS = {"monitor_hygiene_check.py"}
META_NAMES = {"monitor-hygiene"}


def load_job_ids(path: Path) -> dict[str, str]:
    """name -> live job id, read-only (the store the scheduler owns).

    The registry records a job_id, but a role-created job gets a NEW id on every
    machine, so the name is the real join key.
    """
    p = Path(path)
    idx: dict[str, str] = {}
    if not p.exists():
        return idx
    try:
        data = json.loads(p.read_text())
    except Exception:
        return idx
    jobs = data if isinstance(data, list) else data.get("jobs", [])
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    for j in jobs or []:
        if isinstance(j, dict) and j.get("name") and j.get("id"):
            idx[j["name"]] = j["id"]
    return idx


# --------------------------------------------------------------------- loading
def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_registry(path: Path) -> list[dict]:
    data = json.loads(Path(path).read_text())
    rows = data.get("monitors") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise SystemExit(f"monitor_hygiene_check: {path}: no 'monitors' list")
    return rows


def load_executions(path: Path) -> dict[str, list[dict]]:
    """job_id -> [{status, started_at, error}], read-only.

    A missing DB is not an error: a fresh machine has no history yet, and the
    registry's ``never-ran`` invariant is the honest report for that.
    """
    out: dict[str, list[dict]] = {}
    p = Path(path)
    if not p.exists():
        return out
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
    try:
        con.row_factory = sqlite3.Row
        for r in con.execute(
                "SELECT job_id, status, started_at, finished_at, error"
                " FROM executions ORDER BY claimed_at"):
            out.setdefault(r["job_id"], []).append(dict(r))
    finally:
        con.close()
    return out


# --------------------------------------------------------------------- checks
def _newest_run(runs: list[dict]) -> datetime | None:
    stamps = [parse_iso(r.get("started_at")) for r in runs]
    stamps = [s for s in stamps if s]
    return max(stamps) if stamps else None


def check_row(row: dict, runs: list[dict], now: datetime,
              in_store: bool | None = None, live: bool = True) -> list[str]:
    """Return the violation lines for one registry row (empty = healthy).

    ``in_store`` is None when the live cron store could not be consulted (no store
    on this node), True when the row's name is present in it, False when absent.
    ``live=False`` means this node does not host the row at all (a worker/VPS
    profile): only the static invariants apply, so a worker is not spammed with
    the manager's fleet history.
    """
    name = row.get("name", "<unnamed>")
    out: list[str] = []

    if row.get("disposition") == "retired":
        # A retired registration must be GONE from the store, or the retirement is
        # only a claim in this file (the reconciler enforces it).
        if in_store:
            out.append(f"retired-still-registered: '{name}' is marked retired but is "
                       f"still in the live cron store — run "
                       f"scripts/governance/monitor_registry_reconcile.py --apply")
        return out

    # (a) a monitor with no reader
    if (row.get("kind") == "monitor"
            and row.get("deliver_expectation") == "operator"
            and row.get("deliver") == "local"):
        out.append(f"deliver-local: '{name}' delivers to local — a monitor with "
                   f"no reader (PLAN §2.5); set a reader in "
                   f"state/fleet/monitor_registry.json")

    # The contract set: rows the registry owner declares in force. retired rows are
    # gone on purpose; unverified rows are inventoried Layer-3 debt that carries its
    # own note (measured runs, missing fixture, unreconciled delivery) rather than a
    # permanent red. Only contracted rows carry the hard invariants below.
    contracted = row.get("disposition") in ("active", "fixed")

    # (c) an alarm with no fixture: "never fired" is a defect, not a quiet week
    if contracted and row.get("kind") == "monitor" and not row.get("fixture"):
        out.append(f"no-fixture: '{name}' has no fixture path — an alarm with no "
                   f"seeded regression cannot be trusted (PLAN §2.4)")

    if not contracted or not row.get("verified_live", False) or not live:
        return out  # live invariants are for rows in force, reconciled and hosted here

    cadence = int(row.get("cadence_minutes") or 0)
    finished = [r for r in runs if r.get("status") in FINISHED_STATUSES]

    # (e) never ran at all
    if not runs:
        out.append(f"never-ran: '{name}' is registered "
                   f"({row.get('registered_by', '?')}) but has zero recorded "
                   f"executions — a registration nobody verified")
        return out

    # (b) stopped firing: newest run older than 3x cadence
    newest = _newest_run(runs)
    if cadence > 0 and newest is not None:
        age_min = (now - newest).total_seconds() / 60.0
        if age_min > STALE_MULTIPLIER * cadence:
            out.append(f"stale: '{name}' last recorded run "
                       f"{newest.isoformat()} is {age_min:.0f}min old — "
                       f">{STALE_MULTIPLIER}x its {cadence}min cadence")

    # (d) always dark: every finished run failed. The meta-monitor is excluded
    # (see META_SCRIPTS): its non-zero exit IS its alarm, so reading its own
    # failed rows here is a self-latch, not evidence of darkness.
    is_meta = row.get("script") in META_SCRIPTS or name in META_NAMES
    if (not is_meta and len(finished) >= MIN_RUNS
            and all(r["status"] == "failed" for r in finished)):
        oldest_stamps = [parse_iso(r.get("started_at")) for r in finished]
        oldest_stamps = [s for s in oldest_stamps if s]
        since = min(oldest_stamps).isoformat() if oldest_stamps else "unknown"
        completed = sum(1 for r in finished if r["status"] == "completed")
        out.append(f"all-failed: '{name}' {completed}/{len(finished)} recorded "
                   f"runs completed (since {since}) — the monitor is dark, "
                   f"not quiet")
    return out


def run(registry: Path, db: Path, now: datetime,
        advisory: bool = False, jobs: Path | None = None) -> tuple[list[str], list[str]]:
    rows = load_registry(registry)
    executions = load_executions(db)
    store = load_job_ids(jobs) if jobs else {}
    # Nodes differ: the worker/VPS profiles do not run the manager's monitor fleet.
    # If none of the contracted rows are in this node's store, registration checks
    # are meaningless here and are skipped (the row notes keep the debt visible).
    footprint = any(r.get("name") in store for r in rows
                    if r.get("disposition") in ("active", "fixed"))
    findings: list[str] = []
    advisories: list[str] = []
    for row in rows:
        name = row.get("name")
        job_id = row.get("job_id") or store.get(name)
        runs = executions.get(job_id or "", [])
        in_store = None
        hosted = True
        if jobs is not None:
            in_store = name in store
            # "Not our node" is only assertable when the store is non-empty and
            # holds none of the contracted monitors. An absent/empty store carries
            # no information, so the history invariants still apply (fixtures and
            # machines whose store is not yet created).
            if (store and not footprint and not in_store
                    and row.get("disposition") in ("active", "fixed")):
                in_store = None
                hosted = False
        findings.extend(check_row(row, runs, now, in_store=in_store, live=hosted))
        if (row.get("disposition") in ("active", "fixed") and footprint
                and jobs is not None and not in_store and not job_id
                and row.get("verified_live", False)):
            findings.append(
                f"not-registered: '{name}' is in the registry "
                f"({row.get('registered_by', '?')}) but absent from the live cron "
                f"store — the registry claims a monitor that does not exist")
        if advisory and row.get("policy_violation"):
            advisories.append(f"advisory: {name}: {row['policy_violation']}")
    return findings, advisories


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--registry", default=str(DEFAULT_REGISTRY))
    ap.add_argument("--executions-db", default=str(DEFAULT_DB))
    ap.add_argument("--jobs", default=str(DEFAULT_JOBS),
                    help="live cron store (name -> id); read-only")
    ap.add_argument("--now", default=None,
                    help="ISO8601 'now' for deterministic replay/tests")
    ap.add_argument("--advisory", action="store_true",
                    help="also print advisory policy notes (not failures)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    now = parse_iso(args.now) or datetime.now(timezone.utc)
    findings, advisories = run(Path(args.registry), Path(args.executions_db),
                               now, advisory=args.advisory, jobs=Path(args.jobs))

    if args.json:
        print(json.dumps({"findings": findings, "advisories": advisories}, indent=1))
        # A FINDING is a REPORT, not a failure: exit 0. Non-zero is reserved for
        # "the monitor itself could not run" (missing registry / bad args), so the
        # scheduler does not record status=failed and cron-failure-breaker does
        # not PAUSE the alarm (live 2026-10-09, job 2b37597f2687).
        return 0

    for line in findings:
        print(line)
    for line in advisories:
        print(line)
    if findings:
        print(f"monitor-hygiene: {len(findings)} violation(s) — "
              f"registry={args.registry}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
