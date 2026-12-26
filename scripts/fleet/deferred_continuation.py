#!/usr/bin/env python3
"""Durable metadata for existing cron/kanban continuations, never a scheduler.

Callers must use claim before their side effect and retain its token. A lost
acknowledgement is unknown, not permission to dispatch again.
"""
import json
import math
import sqlite3
import time
import uuid
from contextlib import contextmanager


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# Run in installed Hermes' interpreter, not this stdlib helper's interpreter.
# Inspected APIs: cron/jobs.py::{use_cron_store,get_ticker_heartbeat_age,
# get_ticker_success_age}, cron/scheduler_ownership.py::live_gateway_ticking.
# Do NOT call load_jobs/get_job: they can repair stores on read. Read raw JSON.
_PROBE = r'''
import json, sys
from pathlib import Path
from cron.jobs import use_cron_store, get_ticker_heartbeat_age, get_ticker_success_age
from cron.scheduler_ownership import live_gateway_ticking
home = Path(sys.argv[1])
record = live_gateway_ticking(home)
# `live_gateway_ticking` already proves HOME coverage: its record matches
# `hermes_home`, or names the profile in `served_profiles`. A single-profile
# gateway publishes an EMPTY served set (cron/scheduler_ownership.py:88), so
# requiring a roster entry would refuse every continuation on such a node.
home_covered = bool(record)
if not record:
    # Multiplex host ownership is independent of the child's HERMES_HOME.
    # Require a proven PID incarnation AND the explicit published profile roster;
    # do not use host_topology's legacy inferred-default fallback.
    from gateway import host_rendezvous as hr
    host = hr.read_record(hr.ROLE_GATEWAY)
    if host and host.pid and host.create_time is not None and hr.liveness_is_proven(host):
        record = {"served_profiles": list(host.profiles)}
with use_cron_store(home):
    heartbeat = get_ticker_heartbeat_age()
    success = get_ticker_success_age()
print(json.dumps({"live": bool(record), "home_covered": home_covered,
                  "served_profiles": (record or {}).get("served_profiles", []),
                  "heartbeat_age": heartbeat, "success_age": success}))
'''


class HermesRuntime:
    """Read-only adapter; profile home must be explicitly supplied by the caller.

    No gateway-PID-only fallback and no implicit default-profile evidence. Missing
    APIs, stale ticks, missing served set or malformed files all fail closed.
    """
    def __init__(self, profile_home, profile, *, runtime_root=None, python=None):
        from pathlib import Path
        self.home = Path(profile_home).resolve()
        self.profile = profile
        self.root = Path(runtime_root or Path.home() / ".hermes/hermes-agent").resolve()
        self.python = str(python or self.root / "venv/bin/python")

    def evidence(self, job_id):
        import os
        import subprocess
        from datetime import datetime
        try:
            payload = json.loads((self.home / "cron/jobs.json").read_text())
            jobs = payload["jobs"] if isinstance(payload, dict) else payload
            matches = [job for job in jobs if job.get("id") == job_id]
            if len(matches) != 1:
                raise ValueError("existing job reference missing or ambiguous")
            job = matches[0]
            stamp = datetime.fromisoformat(job["next_run_at"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("next_run_at must be timezone aware")
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", HERMES_HOME=str(self.home))
            env.pop("PYTHONPATH", None)
            result = subprocess.run([self.python, "-B", "-c", _PROBE, str(self.home)],
                                    cwd=self.root, env=env, text=True, capture_output=True,
                                    timeout=15, check=True)
            evidence = json.loads(result.stdout)
            evidence.update(profile=self.profile, job_id=job_id,
                            enabled=job.get("enabled") is True and not job.get("paused_at"),
                            state=job.get("state"), next_run=stamp.timestamp())
            return evidence
        except Exception as exc:
            raise ValueError(f"runtime evidence unavailable: {exc}") from exc


class Registry:
    def __init__(self, path, profile, runtime, *, clock=time.time):
        self.path, self.profile, self.runtime, self.clock = str(path), profile, runtime, clock
        with self._db() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS continuations (key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS registry_profile (singleton INTEGER PRIMARY KEY CHECK(singleton=1), profile TEXT NOT NULL)")
            conn.execute("INSERT OR IGNORE INTO registry_profile VALUES (1, ?)", (profile,))
            if conn.execute("SELECT profile FROM registry_profile WHERE singleton=1").fetchone()[0] != profile:
                raise ValueError("registry belongs to a different profile")

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get(self, key):
        with self._db() as conn:
            return self._get(conn, key)

    @staticmethod
    def _get(conn, key):
        row = conn.execute("SELECT data FROM continuations WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _put(conn, row):
        conn.execute("INSERT OR REPLACE INTO continuations VALUES (?,?)", (row["key"], json.dumps(row)))

    def _verify_runtime(self, job_id):
        try:
            evidence = self.runtime.evidence(job_id)
            if not (evidence["profile"] == self.profile and evidence["job_id"] == job_id
                    and evidence["enabled"] is True and evidence["state"] == "scheduled"
                    and evidence["live"] is True
                    and (evidence.get("home_covered") is True
                         or self.profile in evidence["served_profiles"])
                    and all(finite(evidence[k]) and 0 <= evidence[k] <= 180
                            for k in ("heartbeat_age", "success_age"))
                    and finite(evidence["next_run"]) and evidence["next_run"] > self.clock()):
                raise ValueError("unarmed continuation: invalid cron evidence")
            return evidence
        except Exception as exc:
            raise ValueError(f"unarmed continuation: {exc}") from exc

    def register(self, *, key, checkpoint, scope, cost_policy, urgency, owner,
                 due_at, recheck_at, job_id, authorized):
        if (authorized is not True or cost_policy != "cheap-only" or urgency not in ("defer", "batch")
                or not all(isinstance(s, str) and s.strip() for s in (key, checkpoint, scope, owner, job_id))
                or not finite(due_at) or not finite(recheck_at)
                or not self.clock() < recheck_at <= due_at):
            raise ValueError("authorization, checkpoint, scope, owner, cheap-only policy and future recheck/due required")
        self._verify_runtime(job_id)
        row = dict(key=key, checkpoint=checkpoint, scope=scope, cost_policy=cost_policy,
                   urgency=urgency, owner=owner, due_at=due_at, recheck_at=recheck_at,
                   job_id=job_id, authorized=authorized, profile=self.profile, status="pending")
        with self._db() as conn:
            existing = self._get(conn, key)
            if existing:
                immutable = ("checkpoint", "scope", "cost_policy", "urgency", "owner", "due_at", "job_id", "profile")
                if any(existing[k] != row[k] for k in immutable):
                    raise ValueError("idempotency key already registered with different metadata")
                return existing
            self._put(conn, row)
        return row

    def claim(self, key, *, task_status, tier, lease_seconds=300):
        with self._db() as conn:
            row = self._get(conn, key)
            if not row:
                return None
            if row["status"] == "claimed" and row["lease_until"] <= self.clock():
                row["status"] = "unknown"
                self._put(conn, row)
            if row["status"] != "pending":
                return None
            if self.clock() >= row["due_at"]:
                row["status"] = "escalated"
                self._put(conn, row)
                return None
            if (task_status != "scheduled" or tier not in ("free", "cheap")
                    or self.clock() < row["recheck_at"]):
                return None
            if not finite(lease_seconds) or not 1 <= lease_seconds <= 3600:
                raise ValueError("lease must be 1..3600 seconds")
            self._verify_runtime(row["job_id"])
            token = uuid.uuid4().hex
            row.update(status="claimed", token=token, lease_until=self.clock() + lease_seconds)
            self._put(conn, row)
            return token

    def _owned(self, conn, key, token):
        row = self._get(conn, key)
        if (not row or not token or row.get("token") != token
                or row["status"] != "claimed" or row["lease_until"] <= self.clock()):
            raise ValueError("lease is absent, expired, or not owned")
        return row

    def retry(self, key, token, *, reason, delay, definitely_not_dispatched=False):
        """Only a positively known non-dispatch may retry; ambiguous failures stay fenced."""
        if (definitely_not_dispatched is not True or not isinstance(reason, str) or not reason.strip()
                or not finite(delay) or not 1 <= delay <= 3600):
            raise ValueError("retry requires non-dispatch proof, reason and delay 1..3600 seconds")
        with self._db() as conn:
            row = self._owned(conn, key, token)
            row.update(status="pending", recheck_at=min(self.clock() + delay, row["due_at"]),
                       retry_reason=reason, token=None, lease_until=None)
            if self.clock() >= row["due_at"]:
                row["status"] = "escalated"
            self._put(conn, row)
            return row

    def finish(self, key, token):
        with self._db() as conn:
            row = self._get(conn, key)
            if row and row["status"] == "finished" and token and row.get("token") == token:
                return row
            row = self._owned(conn, key, token)
            row.update(status="finished", finished_at=self.clock())
            self._put(conn, row)
            return row

    def audit(self):
        """One watchdog pass; caller reports findings through existing cron/kanban.

        Rows are READ under a short transaction and the per-row scheduler probe
        (a subprocess, ~0.6 s) runs OUTSIDE it: holding ``BEGIN IMMEDIATE``
        while shelling out serialises every register/claim behind the probe and
        blows their 10 s busy timeout once a few receipts exist.
        """
        with self._db() as conn:
            rows = [json.loads(r[0]) for r in conn.execute("SELECT data FROM continuations")]
        reports, transitions = [], []
        for row in rows:
            if row["status"] in ("finished", "cancelled"):
                continue
            if row["status"] == "claimed" and row["lease_until"] <= self.clock():
                transitions.append((row["key"], "unknown", "claimed"))
                row["status"] = "unknown"
            reason, detail = None, None
            if row["status"] == "unknown":
                reason = "unknown"
            elif self.clock() >= row["due_at"]:
                reason = "deadline"
                if row["status"] == "pending":
                    transitions.append((row["key"], "escalated", "pending"))
                    row["status"] = "escalated"
            else:
                try:
                    self._verify_runtime(row["job_id"])
                except ValueError as exc:
                    reason, detail = "orphan", str(exc)
            if reason:
                reports.append(dict(key=row["key"], owner=row["owner"], reason=reason,
                                    detail=detail, job_id=row["job_id"]))
        if transitions:
            with self._db() as conn:
                for key, new, expected in transitions:
                    # Re-read: only apply the transition if the row is still in
                    # the state we based the decision on (a concurrent claim or
                    # cancel must not be overwritten by a stale audit pass).
                    row = self._get(conn, key)
                    if row and row["status"] == expected:
                        row["status"] = new
                        if new == "escalated":
                            row["escalated_at"] = self.clock()
                        self._put(conn, row)
        return reports

    def escalate(self, key):
        """Deadline pass: surface the item, never relax the price policy."""
        with self._db() as conn:
            row = self._get(conn, key)
            if not row or row["status"] in ("finished", "cancelled", "escalated"):
                return row
            if self.clock() < row["due_at"]:
                return row
            row.update(status="escalated", escalated_at=self.clock())
            self._put(conn, row)
            return row

    def cancel(self, key):
        with self._db() as conn:
            row = self._get(conn, key)
            if row and row["status"] != "finished":
                row.update(status="cancelled", cancelled_at=self.clock())
                self._put(conn, row)
            return row

