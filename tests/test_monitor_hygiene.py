"""Layer 1 (PLAN-router-monitor-integrity-2026-09-27) — regression tests for
``scripts/governance/monitor_hygiene_check.py``.

RED-first: this file was written before the check existed and must fail
(exit 2 / FileNotFoundError) until the check, the registry and the fixture land.

Plant coverage mirrors the real 2026-09-27 incident (F7):
  * ``Pricing health monitor`` — 15 recorded runs, 0 completed, deliver=local
  * ``kalman-retune``         — 3 recorded runs, 0 completed
  * ``provider-funded-watch`` / ``deepseek-pricing-watch`` / ``cheap-provider-hunt``
                              — zero executions, paused with no repo-side record
  * ``funding-price-watch``   — green but structurally blind (no sensor events)

Every invariant is stated so it can be FALSE; a planted healthy registry must be
silent and exit 0 (PLAN §2.4 — "never fired" is a defect, not a quiet week).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CHECK = ROOT / "scripts" / "governance" / "monitor_hygiene_check.py"
REGISTRY = ROOT / "state" / "fleet" / "monitor_registry.json"
FIXTURES = ROOT / "tests" / "fixtures" / "monitor_hygiene"
REAL_INCIDENT = FIXTURES / "real_incident_2026-09-27.json"

NOW = "2026-09-27T18:00:00+02:00"

# Mirrors ~/.hermes/profiles/manager/cron/executions.db (schema inspected live).
SCHEMA = """
CREATE TABLE executions (
  id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL,
  source TEXT NOT NULL,
  process_id TEXT NOT NULL,
  pid INTEGER NOT NULL,
  process_started_at INTEGER,
  status TEXT NOT NULL CHECK(status IN
    ('claimed','running','completed','failed','unknown')),
  claimed_at TEXT NOT NULL,
  started_at TEXT,
  finished_at TEXT,
  error TEXT
);
CREATE INDEX idx_executions_job_claimed ON executions(job_id, claimed_at DESC, id DESC);
"""

SIX = [
    "Pricing health monitor",
    "kalman-retune",
    "provider-funded-watch",
    "deepseek-pricing-watch",
    "cheap-provider-hunt",
    "funding-price-watch",
]


def _load_check():
    """Import the check as a module so unit-level helpers are testable."""
    assert CHECK.exists(), f"missing {CHECK}"
    spec = importlib.util.spec_from_file_location("monitor_hygiene_check", CHECK)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def make_db(path: Path, runs: dict) -> Path:
    """Build an executions.db from {job_id: [ {status, started_at}, ... ]}."""
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    n = 0
    for job_id, rows in runs.items():
        for r in rows:
            n += 1
            con.execute(
                "INSERT INTO executions (id, job_id, source, process_id, pid,"
                " process_started_at, status, claimed_at, started_at, finished_at, error)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (f"e{n}", job_id, "cron", "p1", 1, None, r["status"],
                 r.get("started_at") or "", r.get("started_at"),
                 r.get("finished_at"), r.get("error")),
            )
    con.commit()
    con.close()
    return path


def write_registry(path: Path, rows: list) -> Path:
    path.write_text(json.dumps({"_meta": {"test": True}, "monitors": rows}, indent=1))
    return path


def row(name="job", script="x.py", **kw):
    base = {
        "name": name,
        "script": script,
        "schedule": "*/10 * * * *",
        "cadence_minutes": 10,
        "kind": "monitor",
        "deliver": "origin",
        "deliver_expectation": "operator",
        "deliver_audience": "operator",
        "fixture": "tests/fixtures/monitor_hygiene/x.json",
        "last_verified": "2026-09-27",
        "disposition": "active",
        "verified_live": True,
        "enabled": True,
        "job_id": "j1",
        "registered_by": "roles/52-monitor-integrity",
        "note": "",
    }
    base.update(kw)
    return base


RUNS_OK = {
    "j1": [
        {"status": "completed", "started_at": "2026-09-27T17:40:00+02:00",
         "finished_at": "2026-09-27T17:40:05+02:00"},
        {"status": "completed", "started_at": "2026-09-27T17:50:00+02:00",
         "finished_at": "2026-09-27T17:50:05+02:00"},
        {"status": "completed", "started_at": "2026-09-27T17:55:00+02:00",
         "finished_at": "2026-09-27T17:55:05+02:00"},
    ]
}


def run_check(tmp_path, rows, runs, now=NOW, extra=(), store=None):
    reg = write_registry(tmp_path / "registry.json", rows)
    db = make_db(tmp_path / "executions.db", runs)
    jobs = tmp_path / "jobs.json"
    jobs.write_text(json.dumps({"jobs": store or []}))
    cmd = [sys.executable, str(CHECK), "--registry", str(reg),
           "--executions-db", str(db), "--jobs", str(jobs), "--now", now, *extra]
    return subprocess.run(cmd, capture_output=True, text=True)


# ------------------------------------------------------------ EXIT CONTRACT
# A FINDING is a REPORT; a broken monitor is a FAILURE.
#   * exit 0  — ran fine. Clean => silent; findings => printed (the report IS the
#               alert: this is a no_agent job whose stdout is delivered verbatim).
#   * exit != 0 — the monitor itself could not run (missing registry, bad args).
# Rationale (live 2026-10-09, job 2b37597f2687): the script exited 1 to report a
# finding, the scheduler recorded status=failed, and cron-failure-breaker then
# PAUSED the alarm after 2 ticks — so the operator got a "failed" page instead of
# the finding, and the meta-monitor went dark. Same convention as
# vps-health-check.py and fleet_visibility_check.py ("a CLEAN monitor stays
# SILENT"; the monitor's OWN breakage is the only non-zero path).


def test_a_finding_exits_zero_and_is_still_reported(tmp_path):
    p = run_check(tmp_path, [row(deliver="local")], RUNS_OK)
    assert p.returncode == 0, "a finding must not look like a broken monitor"
    assert "deliver-local" in p.stdout, "the finding must still be delivered"


def test_json_mode_reports_findings_and_exits_zero(tmp_path):
    p = run_check(tmp_path, [row(deliver="local")], RUNS_OK, extra=["--json"])
    assert p.returncode == 0, p.stdout
    assert '"findings"' in p.stdout


def test_broken_monitor_still_exits_nonzero(tmp_path):
    """Non-zero stays reserved for 'could not run' (missing registry)."""
    p = subprocess.run([sys.executable, str(CHECK),
                        "--registry", str(tmp_path / "absent.json"),
                        "--executions-db", str(tmp_path / "absent.db")],
                       capture_output=True, text=True)
    assert p.returncode != 0, "an unrunnable monitor must fail loudly"


# ---------------------------------------------------------------- clean = silent
def test_silent_and_zero_when_clean(tmp_path):
    p = run_check(tmp_path, [row()], RUNS_OK)
    assert p.returncode == 0, p.stdout + p.stderr
    assert p.stdout.strip() == "", f"a clean registry must be silent, got: {p.stdout!r}"


# ------------------------------------------------------------- invariant (a–d)
def test_deliver_local_is_reported(tmp_path):
    p = run_check(tmp_path, [row(deliver="local")], RUNS_OK)
    assert p.returncode == 0
    assert "deliver-local" in p.stdout, p.stdout
    assert "job" in p.stdout


def test_monitor_without_fixture_is_reported(tmp_path):
    p = run_check(tmp_path, [row(fixture=None)], RUNS_OK)
    assert p.returncode == 0
    assert "no-fixture" in p.stdout, p.stdout


def test_stale_monitor_is_reported(tmp_path):
    """Last run 5x cadence old (> 3x cadence) must fire."""
    stale = {"j1": [{"status": "completed",
                     "started_at": "2026-09-27T17:08:00+02:00",
                     "finished_at": "2026-09-27T17:08:05+02:00"}]}
    p = run_check(tmp_path, [row()], stale)
    assert p.returncode == 0
    assert "stale" in p.stdout, p.stdout


def test_all_failed_history_is_reported(tmp_path):
    failed = {"j1": [{"status": "failed", "started_at": f"2026-09-27T17:{m}:00+02:00"}
                     for m in ("00", "10", "20", "30")]}
    p = run_check(tmp_path, [row()], failed)
    assert p.returncode == 0
    assert "all-failed" in p.stdout, p.stdout


def test_all_failed_label_reports_completed_over_finished(tmp_path):
    """The count labels COMPLETED/FINISHED (was N/N, which read as 'all ran')."""
    failed = {"j1": [{"status": "failed", "started_at": f"2026-09-27T17:{m}:00+02:00"}
                     for m in ("00", "10", "20", "30")]}
    p = run_check(tmp_path, [row()], failed)
    assert "0/4 recorded runs completed" in p.stdout, p.stdout


def test_meta_monitor_failed_history_is_not_self_flagged(tmp_path):
    """The meta-monitor's own non-zero exits are its ALARMS, not darkness.

    Reproduces the live 2026-10-08 latch: monitor-hygiene exits non-zero to
    report a finding, the scheduler records status=failed, and invariant (d)
    then read those failures as 'the monitor is dark', re-firing forever. The
    meta-monitor must be exempt from (d); its liveness is (b)/(e) + the liveness
    watchdog.
    """
    rows = [row(name="monitor-hygiene", script="monitor_hygiene_check.py",
                job_id="mh", cadence_minutes=15)]
    failed = {"mh": [{"status": "failed", "started_at": f"2026-09-27T17:{m}:00+02:00"}
                     for m in (30, 40, 50, 55)]}
    p = run_check(tmp_path, rows, failed,
                  store=[{"id": "mh", "name": "monitor-hygiene"}])
    assert p.returncode == 0, p.stdout
    assert "all-failed" not in p.stdout, p.stdout


def test_never_ran_monitor_is_reported(tmp_path):
    p = run_check(tmp_path, [row(job_id="never")], {})
    assert p.returncode == 0
    assert "never-ran" in p.stdout, p.stdout


def test_retired_rows_are_exempt(tmp_path):
    """A retired monitor is gone on purpose: no fixture/recency/failure duties."""
    p = run_check(tmp_path, [row(disposition="retired", fixture=None, job_id="gone")], {})
    assert p.returncode == 0, p.stdout
    assert p.stdout.strip() == ""


def test_unverified_rows_are_exempt_from_live_invariants(tmp_path):
    """Rows the registry owner has not verified live are Layer-3 debt, not lies."""
    p = run_check(tmp_path, [row(verified_live=False, job_id="unknown")], {})
    assert p.returncode == 0, p.stdout


def test_unverified_row_absent_from_nonempty_store_is_exempt(tmp_path):
    """A verified_live:false row does NOT trip `not-registered` even when the
    store is populated (the live 2026-10-08 `fleet-visibility` typo class: a
    deliberately-unverified active row was reported as a missing registration
    on every tick)."""
    rows = [row(name="present", job_id=None),
            row(name="deployed-later", verified_live=False, job_id=None)]
    p = run_check(tmp_path, rows, RUNS_OK, store=[{"id": "j1", "name": "present"}])
    assert p.returncode == 0, p.stdout
    assert "not-registered" not in p.stdout, p.stdout


# -------------------------------------------- store-side invariants (registry vs cron store)
def test_not_registered_row_is_reported(tmp_path):
    """A registry row absent from the live cron store is a claim, not a monitor."""
    rows = [row(name="present", job_id=None), row(name="missing", job_id=None)]
    p = run_check(tmp_path, rows, RUNS_OK, store=[{"id": "abc", "name": "present"}])
    assert p.returncode == 0
    assert any(ln.startswith("not-registered:") and "missing" in ln
               for ln in p.stdout.splitlines()), p.stdout
    assert "not-registered: 'present'" not in p.stdout


def test_retired_row_still_in_store_is_reported(tmp_path):
    """Retirement is only real when the registration is gone."""
    rows = [row(name="present", job_id=None),
            row(name="gone", disposition="retired", job_id=None,
                note="frozen 2026-09-10 (token-bleed)")]
    store = [{"id": "abc", "name": "present"}, {"id": "zzz", "name": "gone"}]
    p = run_check(tmp_path, rows, {}, store=store)
    assert any(ln.startswith("retired-still-registered:") and "gone" in ln
               for ln in p.stdout.splitlines()), p.stdout


def test_retired_row_absent_from_store_is_silent(tmp_path):
    rows = [row(name="present", job_id=None),
            row(name="gone", disposition="retired", job_id=None, note="retired 2026-09-27")]
    store = [{"id": "abc", "name": "present"}]
    p = run_check(tmp_path, rows, {"abc": RUNS_OK["j1"]}, store=store)
    assert p.returncode == 0, p.stdout
    assert p.stdout.strip() == "", p.stdout


def test_worker_node_without_the_monitor_fleet_is_not_noisy(tmp_path):
    """A node whose store has none of the contracted monitors must not spam."""
    p = run_check(tmp_path, [row(name="manager-only", job_id=None)], RUNS_OK,
                  store=[{"id": "x", "name": "some-worker-job"}])
    assert p.returncode == 0, p.stdout


# ------------------------------------------------------- read-only guarantee
def test_check_is_read_only(tmp_path):
    reg = write_registry(tmp_path / "registry.json", [row()])
    db = make_db(tmp_path / "executions.db", RUNS_OK)
    before = (hashlib.sha256(reg.read_bytes()).hexdigest(),
              hashlib.sha256(db.read_bytes()).hexdigest())
    subprocess.run([sys.executable, str(CHECK), "--registry", str(reg),
                    "--executions-db", str(db), "--now", NOW],
                   capture_output=True, text=True)
    after = (hashlib.sha256(reg.read_bytes()).hexdigest(),
             hashlib.sha256(db.read_bytes()).hexdigest())
    assert before == after, "the hygiene check must never write"


# ------------------------------------------- end-to-end: the REAL incident
def test_real_incident_fixture_would_have_fired(tmp_path):
    """PLAN §2.4/§3: the alarm ships with a seeded fixture using real numbers."""
    assert REAL_INCIDENT.exists(), f"missing real-incident fixture {REAL_INCIDENT}"
    fx = json.loads(REAL_INCIDENT.read_text())
    reg = write_registry(tmp_path / "registry.json", fx["registry_rows"])
    db = make_db(tmp_path / "executions.db", fx["runs"])
    jobs = tmp_path / "jobs.json"
    # the pre-fix store really did contain all six registrations
    jobs.write_text(json.dumps({"jobs": [
        {"id": r["job_id"], "name": r["name"]} for r in fx["registry_rows"]]}))
    p = subprocess.run([sys.executable, str(CHECK), "--registry", str(reg),
                        "--executions-db", str(db), "--jobs", str(jobs),
                        "--now", fx["now"]],
                       capture_output=True, text=True)
    out = p.stdout
    assert p.returncode == 0, "a finding is a report; see the exit contract"
    # deliver=local on a live monitor
    assert "deliver-local" in out and "Pricing health monitor" in out, out
    # 15 runs, 0 completed
    assert "all-failed" in out, out
    for name in ("Pricing health monitor", "kalman-retune"):
        assert any(line.startswith("all-failed:") and name in line
                   for line in out.splitlines()), out
    for name in ("provider-funded-watch", "deepseek-pricing-watch",
                 "cheap-provider-hunt"):
        assert any(line.startswith("never-ran:") and name in line
                   for line in out.splitlines()), out
    # the fixture documents what it expects (guards against fixture rot)
    for kind in fx["expected_findings"]:
        assert kind in out, f"fixture expected {kind} but check printed: {out}"


def test_fixture_records_fifteen_unsuccessful_pricing_health_runs():
    fx = json.loads(REAL_INCIDENT.read_text())
    runs = fx["runs"]["e7c5d5534f00"]
    assert len(runs) == 15, "the real incident had exactly 15 pricing-health runs"
    assert all(r["status"] == "failed" for r in runs)


def test_post_fix_state_is_silent(tmp_path):
    """The complement of the incident fixture: once the fixed monitors complete a
    run and deliver to a reader, the check must go quiet (no permanent red)."""
    fx = json.loads(REAL_INCIDENT.read_text())
    fixed = {
        "Pricing health monitor": ("origin", "pricing_health_monitor.json"),
        "kalman-retune": ("origin", "kalman_retune.json"),
        "funding-price-watch": ("signal:group:OPERATOR=", "funding_price_watch.json"),
    }
    retired = {"provider-funded-watch", "deepseek-pricing-watch", "cheap-provider-hunt"}
    rows = []
    for r in fx["registry_rows"]:
        if r["name"] in fixed:
            target, fixture = fixed[r["name"]]
            r = dict(r, deliver=target, fixture=f"tests/fixtures/monitor_hygiene/{fixture}",
                     disposition="fixed", policy_violation=None,
                     note="fixed 2026-09-27 by roles/52-monitor-integrity + role 43")
        elif r["name"] in retired:
            r = dict(r, disposition="retired", fixture=None,
                     note="retired 2026-09-27: explicit disposition recorded in the registry")
        rows.append(r)

    runs = {k: list(v) for k, v in fx["runs"].items()}
    fresh = {"status": "completed", "started_at": "2026-09-27T17:55:00+02:00",
             "finished_at": "2026-09-27T17:55:02+02:00"}
    for r in fx["registry_rows"]:
        if r["name"] in fixed:
            runs[r["job_id"]] = runs.get(r["job_id"], []) + [fresh]
    p = run_check(tmp_path, rows, runs)
    assert p.returncode == 0, p.stdout
    assert p.stdout.strip() == "", p.stdout


# ------------------------------------------------------- the committed registry
def test_registry_exists_and_is_well_formed():
    assert REGISTRY.exists(), f"missing {REGISTRY}"
    reg = json.loads(REGISTRY.read_text())
    rows = reg["monitors"]
    assert isinstance(rows, list) and rows
    required = {"name", "script", "schedule", "cadence_minutes", "kind", "deliver",
                "deliver_expectation", "fixture", "last_verified", "disposition",
                "registered_by", "note"}
    names = {r["name"] for r in rows}
    for name in SIX:
        assert name in names, f"{name} missing from the monitor registry"
    for r in rows:
        missing = required - set(r)
        assert not missing, f"{r.get('name')}: missing keys {sorted(missing)}"
        assert r["disposition"] in ("active", "retired", "fixed", "unverified"), r
        assert r["kind"] in ("monitor", "plumbing"), r
        assert r["deliver_expectation"] in ("operator", "none", "unreconciled"), r
        if r["disposition"] == "retired":
            assert r["note"], f"retired row {r['name']} must say WHY"
    # every dark monitor carries an explicit disposition, never a silent gap
    for r in rows:
        if r["name"] in SIX:
            assert r["disposition"] in ("fixed", "retired"), r
    # the six have a documented reason for their disposition
    for r in rows:
        if r["name"] in SIX:
            assert len(r["note"]) > 40, f"{r['name']}: disposition without a reason"
    # Registry rows that are still local delivery must not be quietly green:
    # they are either plumbing (state-only) or carry an explicit policy note.
    for r in rows:
        if r["deliver"] == "local" and r["kind"] == "monitor":
            assert r["deliver_expectation"] == "unreconciled", r
            assert r["policy_violation"], r


def test_registry_monitors_expecting_a_reader_do_not_deliver_local():
    """Accept criterion §4 Layer 1: 0 monitors with deliver=local."""
    rows = json.loads(REGISTRY.read_text())["monitors"]
    bad = [r["name"] for r in rows
           if r["kind"] == "monitor" and r["deliver_expectation"] == "operator"
           and r["deliver"] == "local"]
    assert bad == [], f"monitors with no reader: {bad}"


def test_registry_fixture_paths_exist_on_disk():
    rows = json.loads(REGISTRY.read_text())["monitors"]
    missing = [r["name"] for r in rows
               if r["fixture"] and not (ROOT / r["fixture"]).exists()]
    assert missing == [], f"registry rows point at missing fixtures: {missing}"


@pytest.mark.parametrize("field", ["cadence_minutes"])
def test_cadence_is_numeric(field):
    rows = json.loads(REGISTRY.read_text())["monitors"]
    for r in rows:
        assert isinstance(r[field], int) and r[field] > 0, r
