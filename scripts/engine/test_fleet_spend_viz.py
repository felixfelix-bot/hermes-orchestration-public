#!/usr/bin/env python3
"""Contract tests for scripts/engine/fleet_spend_viz.py.

These guard the two things that actually broke in production:

  1. THE STUB TRAP. The dashboards were once rendered from a node-local
     `zai_usage.db` holding 1,545 api_calls rows instead of the authoritative
     ~529k-row record on the router host. The result was a chart claiming 99.9%
     of all tokens landed in one hour — an artifact of a 0.3% sample. The
     renderer must refuse a DB below MIN_ROWS rather than publish a stub-derived
     chart.

  2. THE SILENT-OK TRAP (same class that blocked the P1 relay readback). A
     "success" signal must be tied to something the tool actually prints;
     a render that writes no file must not be reported as success.

Run: python3 -m pytest scripts/engine/test_fleet_spend_viz.py -q
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "engine" / "fleet_spend_viz.py"

SCHEMA = """
CREATE TABLE api_calls (
    id INTEGER PRIMARY KEY, ts REAL, key_name TEXT, model TEXT,
    prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
    cost_usd REAL, cached_tokens INTEGER, caller TEXT,
    status_code INTEGER, duration_ms INTEGER, session_id TEXT
);
CREATE TABLE flat_router_shadow_decisions (
    id INTEGER PRIMARY KEY, ts REAL, best_key_choice TEXT, agreement INTEGER
);
CREATE TABLE anomaly_events (id INTEGER PRIMARY KEY, ts REAL, kind TEXT);
CREATE TABLE provider_exhaustion (id INTEGER PRIMARY KEY, ts REAL, key_name TEXT);
CREATE TABLE pressure_decisions (id INTEGER PRIMARY KEY, ts REAL);
CREATE TABLE kalman_samples (id INTEGER PRIMARY KEY, ts REAL, burn_rate_tph REAL);
CREATE TABLE task_duration_samples (id INTEGER PRIMARY KEY, ts REAL, outcome TEXT);
CREATE TABLE task_events (id INTEGER PRIMARY KEY, ts REAL);
CREATE TABLE key_decisions (id INTEGER PRIMARY KEY, ts REAL);
CREATE TABLE routing_profit (id INTEGER PRIMARY KEY, ts REAL, provider_used TEXT);
CREATE TABLE routing_shadow_decisions (id INTEGER PRIMARY KEY, ts REAL);
CREATE TABLE key_health (
    key_name TEXT, healthy INTEGER, failure_count INTEGER, last_error_type TEXT
);
"""


def make_db(path: Path, *, n_calls: int, days: int = 10) -> Path:
    """Build a synthetic DB with `n_calls` api_calls rows spread over `days`."""
    if path.exists():
        path.unlink()
    c = sqlite3.connect(path)
    c.executescript(SCHEMA)
    base = 1_792_000_000.0
    rows = []
    for i in range(n_calls):
        ts = base + (i / max(1, n_calls)) * days * 86400
        key = "deepseek" if i % 3 else "ours"
        model = "deepseek/deepseek-flash" if key == "deepseek" else "glm-5.3"
        # 'ours' is the subscription lane: cost_usd is 0 for every row
        cost = 0.0 if key == "ours" else 0.00004
        rows.append((ts, key, model, 1000, 10, 1010, cost, 900))
    c.executemany("INSERT INTO api_calls (ts,key_name,model,prompt_tokens,"
                  "completion_tokens,total_tokens,cost_usd,cached_tokens) "
                  "VALUES (?,?,?,?,?,?,?,?)", rows)
    c.executemany("INSERT INTO flat_router_shadow_decisions (ts,best_key_choice,agreement) "
                  "VALUES (?,NULL,0)", [(base + i, ) for i in range(50)])
    c.executemany("INSERT INTO task_duration_samples (ts,outcome) VALUES (?,?)",
                  [(base + i, "reclaimed" if i % 2 else "completed") for i in range(40)])
    c.executemany("INSERT INTO key_health (key_name,healthy,failure_count,last_error_type) "
                  "VALUES (?,?,?,?)",
                  [("deepseek", 1, 0, None), ("routstrd", 0, 29, "dispatch_fail")])
    c.execute("INSERT INTO anomaly_events (ts,kind) VALUES (?,?)", (base + 10, "warn"))
    c.execute("INSERT INTO kalman_samples (ts,burn_rate_tph) VALUES (?,?)", (base + 5, 1.5))
    c.execute("INSERT INTO provider_exhaustion (ts,key_name) VALUES (?,?)", (base + 6, "ours"))
    c.commit()
    c.close()
    return path


# ---------------------------------------------------------------- stub refusal

def test_refuses_a_stub_db(tmp_path):
    """A node-local stub (1,545 rows) must NOT be rendered."""
    stub = make_db(tmp_path / "stub.db", n_calls=1_545)
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(stub),
                        "--outdir", str(tmp_path / "out"), "--min-rows", "100000"],
                       capture_output=True, text=True)
    assert r.returncode != 0, "a stub DB must exit non-zero, not render"
    assert "stub" in (r.stderr + r.stdout).lower()
    # a refusal must publish nothing — not even the generation pointer
    assert not (tmp_path / "out" / "current").exists()
    assert not (tmp_path / "out" / "fleet-spend-patterns.png").exists()
    assert not (tmp_path / "out" / "fleet-health.png").exists()


def test_renders_an_authoritative_db(tmp_path):
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                        "--outdir", str(out), "--min-rows", "100000"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    gen = _published(out)
    for name in ("fleet-spend-patterns.png", "fleet-health.png"):
        q = gen / name
        assert q.exists(), f"{name} not written"
        assert q.stat().st_size > 20_000, f"{name} suspiciously small"


def test_reports_each_written_file(tmp_path):
    """The tool must NAME what it wrote — an unverified 'ok' is not success."""
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                        "--outdir", str(tmp_path / "out"), "--min-rows", "100000"],
                       capture_output=True, text=True)
    assert r.returncode == 0
    assert "fleet-spend-patterns.png" in r.stdout
    assert "fleet-health.png" in r.stdout


def test_missing_db_exits_nonzero(tmp_path):
    r = subprocess.run([sys.executable, str(SCRIPT),
                        "--db", str(tmp_path / "nope.db"),
                        "--outdir", str(tmp_path / "out")],
                       capture_output=True, text=True)
    assert r.returncode != 0
    assert "no authoritative usage DB" in (r.stderr + r.stdout)


# ---------------------------------------------------------------- source guards

def test_docstring_warns_about_the_stub_trap():
    src = SCRIPT.read_text()
    assert "stub" in src.lower()
    assert "529" in src or "authoritative" in src.lower()


def test_min_rows_default_is_not_trivially_small():
    """The guard is only real if the default floor is meaningful."""
    src = SCRIPT.read_text()
    assert "MIN_ROWS = 100_000" in src


def test_plot_names_match_the_digest_chain():
    """digest_plots.py looks for <viz_dir>/<plot>.png; the names must line up."""
    src = SCRIPT.read_text()
    assert 'fleet-spend-patterns.png' in src
    assert 'fleet-health.png' in src


# ------------------------------------------------- new contract boundaries (R1)

def test_max_min_rows_cannot_be_lowered(tmp_path):
    """The stub floor is a SAFETY property: --min-rows may RAISE it but must
    NOT lower it. `--min-rows 1` previously rendered the known stub straight
    into the viz dir, which the digest would then attach."""
    stub = make_db(tmp_path / "stub.db", n_calls=1_545)
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(stub),
                        "--outdir", str(tmp_path / "out"), "--min-rows", "1"],
                       capture_output=True, text=True)
    assert r.returncode != 0, "lowering --min-rows must not bypass the stub guard"
    assert not (tmp_path / "out" / "fleet-spend-patterns.png").exists()


def test_min_rows_may_be_raised(tmp_path):
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                        "--outdir", str(tmp_path / "out"), "--min-rows", "500000"],
                       capture_output=True, text=True)
    assert r.returncode != 0, "raising the floor above the DB must refuse"


def test_survives_absent_optional_tables(tmp_path):
    """task_duration_samples / flat_router_shadow_decisions may be absent; the
    render must DEGRADE, not abort (an abort left a stale PNG attachable)."""
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    c = sqlite3.connect(db)
    c.execute("DROP TABLE task_duration_samples")
    c.execute("DROP TABLE flat_router_shadow_decisions")
    c.commit(); c.close()
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                        "--outdir", str(out), "--min-rows", "100000"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1500:]
    assert (_published(out) / "fleet-health.png").exists()


def test_survives_empty_shadow_table(tmp_path):
    """An EMPTY shadow table must not divide by zero."""
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    c = sqlite3.connect(db)
    c.execute("DELETE FROM flat_router_shadow_decisions")
    c.commit(); c.close()
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                        "--outdir", str(out), "--min-rows", "100000"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1500:]


def _published(out):
    """Resolve the visible generation dir via the `current` symlink."""
    link = out / "current"
    assert link.is_symlink(), f"no current/ symlink in {sorted(p.name for p in out.iterdir())}"
    return out / os.readlink(link)


def test_publishes_a_generation_and_exposes_no_staging(tmp_path):
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                        "--outdir", str(out), "--min-rows", "100000"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1500:]
    gen = _published(out)
    assert sorted(p.name for p in gen.iterdir()) == [
        "fleet-health.png", "fleet-spend-patterns.png"]
    # the directory the operator/digest sees must contain ONLY the pointer plus
    # the live generation — no leftover staging dirs
    top = sorted(p.name for p in out.iterdir())
    assert set(top) == {"current", gen.name}, top


def test_second_generation_replaces_the_first_atomically(tmp_path):
    """The visible pointer must move from one COMPLETE generation to the next."""
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    out = tmp_path / "out"
    for _ in range(2):
        r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                            "--outdir", str(out), "--min-rows", "100000"],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-1200:]
    gen = _published(out)
    assert sorted(p.name for p in gen.iterdir()) == [
        "fleet-health.png", "fleet-spend-patterns.png"]
    # old generations are pruned, so staging cannot accumulate
    assert len(list(out.glob(".gen-*"))) == 1, sorted(p.name for p in out.iterdir())


def test_publish_failure_preserves_the_previous_generation(tmp_path):
    """The failure mode the reviewer said was untested: the flip itself fails.

    Staged generations are prepared, then `commit_generation` is exercised
    directly with a token whose generation dir was never created — the exact
    "publish cannot complete" path. The previously published generation must
    still resolve, and its bytes must be untouched.
    """
    import importlib.util
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    out = tmp_path / "out"
    r0 = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                         "--outdir", str(out), "--min-rows", "100000"],
                        capture_output=True, text=True)
    assert r0.returncode == 0, r0.stderr[-1200:]
    gen0 = _published(out)
    before = {p.name: p.read_bytes() for p in gen0.iterdir()}

    spec = importlib.util.spec_from_file_location("fsv", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    with pytest.raises(RuntimeError):
        m.commit_generation(out, "nonexistent-token", ["fleet-health.png"])

    gen1 = _published(out)
    after = {p.name: p.read_bytes() for p in gen1.iterdir()}
    assert gen1 == gen0, "a failed publish must not move the visible pointer"
    assert after == before, "a failed publish must not alter published bytes"


def test_incomplete_generation_is_refused(tmp_path):
    """A staged generation missing one figure must never be published."""
    import importlib.util
    out = tmp_path / "out"
    out.mkdir()
    spec = importlib.util.spec_from_file_location("fsv", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    token = "tok"
    gen = m._generation_dir(out, token)
    gen.mkdir()
    (gen / "fleet-health.png").write_bytes(b"x" * 30_000)   # only one of two
    with pytest.raises(RuntimeError):
        m.commit_generation(out, token, ["fleet-spend-patterns.png", "fleet-health.png"])
    # and nothing became visible
    assert not (out / "current").exists()


def test_floor_cannot_be_lowered_and_reports_why(tmp_path):
    """Behavioural: the refusal must be observable and produce NO output."""
    stub = make_db(tmp_path / "stub.db", n_calls=1_545)
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(stub),
                        "--outdir", str(out), "--min-rows", "1"],
                       capture_output=True, text=True)
    assert r.returncode != 0, "lowering --min-rows must not bypass the floor"
    assert "stub" in (r.stderr + r.stdout).lower()
    assert not out.exists() or not list(out.iterdir()), "refusal must write nothing"


def test_empty_task_duration_table_does_not_crash(tmp_path):
    """Panel C's empty boundary (panel E's was covered, C's was not)."""
    db = make_db(tmp_path / "full.db", n_calls=120_000)
    c = sqlite3.connect(db)
    c.execute("DELETE FROM task_duration_samples")
    c.commit(); c.close()
    out = tmp_path / "out"
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                        "--outdir", str(out), "--min-rows", "100000"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-1500:]
    assert (_published(out) / "fleet-health.png").exists()


def test_sender_attachment_filter_rejects_stale_and_undersized(tmp_path):
    """Behavioural: run the sender's python filter for real and assert it drops
    missing / tiny / stale paths — not a source-string grep."""
    import json as _json
    import time as _time
    fresh = tmp_path / "fresh.png"
    fresh.write_bytes(b"x" * 30_000)
    tiny = tmp_path / "tiny.png"
    tiny.write_bytes(b"x" * 100)
    missing = tmp_path / "gone.png"
    stale = tmp_path / "stale.png"
    stale.write_bytes(b"x" * 30_000)
    old = _time.time() - 86_400
    os.utime(stale, (old, old))

    sh = (REPO / "scripts" / "engine" / "send-viz-signal.sh").read_text()
    # extract the embedded python filter and run it with the same args contract
    body = sh.split("python3 -c \"", 1)[1].split('\n" "$@"', 1)[0]
    body = body.replace("'$ACCOUNT'", "'acct'").replace("'$GROUP_ID'", "'grp'")
    script = tmp_path / "filter.py"
    script.write_text(body)
    r = subprocess.run(
        [sys.executable, str(script), str(fresh), str(tiny), str(missing), str(stale)],
        capture_output=True, text=True,
        env={**os.environ, "VIZ_RUN_EPOCH": str(int(_time.time())), "SEND_VIZ_MSG": ""})
    assert r.returncode == 0, r.stderr[-1200:]
    payload = _json.loads(r.stdout.strip().splitlines()[-1])
    attached = payload["params"]["attachments"]
    assert attached == [str(fresh)], attached
    assert "stale" in r.stderr and "undersized" in r.stderr


def test_explicit_db_never_falls_back_to_another_database(tmp_path):
    """A named --db is authoritative — never silently substituted.

    Found while rebasing 2026-10-15: `--db /tmp/typo.db` fell through to the
    default DB and happily rendered a chart from a DIFFERENT database. The
    numbers looked plausible, which is the dangerous part: a mistyped path
    silently produced a chart for the wrong data.

    This also pins the isolation the other tests quietly depended on — they only
    passed when no authoritative DB happened to exist on the machine.
    """
    r = subprocess.run([sys.executable, str(SCRIPT),
                        "--db", str(tmp_path / "does-not-exist.db"),
                        "--outdir", str(tmp_path / "out")],
                       capture_output=True, text=True)
    assert r.returncode != 0, "a missing explicit --db must fail, not fall back"
    assert not (tmp_path / "out" / "current").exists(), (
        "nothing may be written when the named database is missing")


def test_explicit_empty_db_does_not_fall_back_to_the_ambient_ledger(tmp_path):
    """`--db ""` is an EXPLICIT argument, not an absent one (review HIGH).

    The first fix distinguished explicit from absent with truthiness (`if explicit:`),
    so `--db ""` was reclassified as "no --db given" and cascaded to
    $FLEET_USAGE_DB / the default ledger — preserving the exact wrong-database
    failure mode the fix existed to remove.

    The distinction must be `is not None`, and an empty explicit value must be
    rejected outright.
    """
    env = dict(os.environ)
    env.pop("FLEET_USAGE_DB", None)
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", "",
                        "--outdir", str(tmp_path / "out")],
                       capture_output=True, text=True, env=env)
    assert r.returncode != 0, "an explicit empty --db must fail, not fall back"


def test_explicit_empty_db_fails_even_with_a_valid_env_ledger(tmp_path, monkeypatch):
    """The specific escape: an ambient FLEET_USAGE_DB must not rescue `--db ""`."""
    db = make_db(tmp_path / "real.db", n_calls=120_000)
    env = dict(os.environ, FLEET_USAGE_DB=str(db))
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", "",
                        "--outdir", str(tmp_path / "out")],
                       capture_output=True, text=True, env=env)
    assert r.returncode != 0, "ambient env ledger rescued an explicit empty --db"
    assert not (tmp_path / "out" / "current").exists()


def test_missing_explicit_db_writes_nothing_anywhere(tmp_path):
    """The LOW finding: assert nothing was written under the repo/outdir either,
    not just that the generation pointer is absent.
    """
    outdir = tmp_path / "out"
    r = subprocess.run([sys.executable, str(SCRIPT),
                        "--db", str(tmp_path / "nope.db"), "--outdir", str(outdir)],
                       capture_output=True, text=True)
    assert r.returncode != 0
    assert not outdir.exists() or not any(outdir.iterdir()), (
        "a failed resolve must leave the outdir empty")


def test_env_db_is_authoritative_like_the_flag(tmp_path):
    """$FLEET_USAGE_DB and --db express the same intent (review HIGH r2).

    Making --db authoritative but leaving the env var a disposable hint meant
    `FLEET_USAGE_DB=/tmp/typo.db` silently rendered from the DEFAULT ledger —
    the same wrong-but-plausible-chart failure, just spelled differently.
    """
    env = dict(os.environ, FLEET_USAGE_DB=str(tmp_path / "typo.db"))
    r = subprocess.run([sys.executable, str(SCRIPT), "--outdir", str(tmp_path / "out")],
                       capture_output=True, text=True, env=env)
    assert r.returncode != 0, "env-named missing DB fell back to the default ledger"


def test_named_small_db_is_still_refused(tmp_path):
    """DECISION (not a bug): a named small DB is REFUSED, deliberately.

    Round-2 review asked for a named DB below the floor to render with a warning.
    Rejected: refusing a stub is the point of this guard — 1,545 rows "still look
    plausible", which is the defect it exists to prevent, and naming the file does
    not make the sample complete. `--min-rows` may only RAISE the floor.

    This test pins the decision so a future reviewer sees it was considered
    rather than missed.
    """
    db = make_db(tmp_path / "tiny.db", n_calls=5)
    r = subprocess.run([sys.executable, str(SCRIPT), "--db", str(db),
                        "--outdir", str(tmp_path / "out")],
                       capture_output=True, text=True)
    assert r.returncode != 0, "a named sub-floor DB rendered — guard bypassed"


def test_default_path_still_refuses_a_stub(tmp_path):
    """The floor must still protect the un-named path — this is the original defect."""
    stub = make_db(tmp_path / "stub.db", n_calls=10)
    env = dict(os.environ, FLEET_USAGE_DB=str(stub))
    r = subprocess.run([sys.executable, str(SCRIPT), "--outdir", str(tmp_path / "out")],
                       capture_output=True, text=True, env=env)
    assert r.returncode != 0, "a stub was accepted"
