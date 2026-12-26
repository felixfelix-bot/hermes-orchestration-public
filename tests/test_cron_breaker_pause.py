"""The cron-failure-breaker must be able to PAUSE, and must act on the right store.

2026-10-19 (why the operator kept seeing the same page):
  * the breaker paused via the bare `hermes` launcher, which execs a pinned tool-python
    WITHOUT PyYAML -> `hermes cron pause` died with `ModuleNotFoundError: No module named
    'yaml'`. The pause therefore ALWAYS failed on this host, so the job was never recorded
    in state and the breaker re-paged the identical failure every 15 minutes forever.
  * ten identical `cron-failure-breaker` jobs were enabled, so the same page was emitted
    ten times per interval.
  * the job it tripped on lived in a different cron store than the ambient HERMES_HOME,
    so even a working CLI answered "Job ... not found".
  * the tripped job belonged to an orphaned, no-longer-executed store.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Load the REPO copy under test (never the live one): a test that reads the deployed file
# cannot detect a regression in the change being reviewed — the non-vacuity reverts would
# silently pass. Path is env-overridable for the revert check.
BREAKER = Path(os.environ.get(
    "BREAKER_PATH", HERE.parent / "scripts" / "governance" / "cron_failure_breaker.py"))


def _load():
    spec = importlib.util.spec_from_file_location("cfb_test", BREAKER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["cfb_test"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_pause_prefers_a_working_interpreter(tmp_path):
    """A venv hermes must be tried BEFORE the configured binary: the launcher's pinned
    tool-python has no PyYAML, which is what made every pause fail."""
    mod = _load()
    cands = mod._hermes_candidates("/usr/bin/hermes")
    assert cands, "no interpreter candidates"
    venv = str(Path.home() / ".hermes" / "hermes-agent" / "venv" / "bin" / "hermes")
    if Path(venv).exists():
        assert cands[0] == venv, f"venv interpreter not preferred first: {cands}"
    assert "/usr/bin/hermes" in cands, "the configured binary was dropped entirely"


def test_pause_passes_the_jobs_store_home(tmp_path, monkeypatch):
    """A job found in another store must be paused with THAT store's HERMES_HOME, or the
    CLI answers 'not found' and the breaker can never clear the condition."""
    mod = _load()
    seen = {}

    class P:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(cmd, capture_output=True, text=True, timeout=60, env=None):
        seen["cmd"] = cmd
        seen["home"] = (env or {}).get("HERMES_HOME")
        return P()

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    ok, detail = mod.pause_job("/usr/bin/hermes", "abc123",
                              hermes_home="/home/x/.hermes/profiles/worker-base")
    assert ok and detail == ""
    assert seen["home"] == "/home/x/.hermes/profiles/worker-base", (
        f"HERMES_HOME not forwarded to the CLI: {seen}")


def test_home_for_jobs_file_maps_the_store():
    mod = _load()
    assert mod._home_for_jobs_file("/home/u/.hermes/cron/jobs.json") == "/home/u/.hermes"
    assert mod._home_for_jobs_file(
        "/home/u/.hermes/profiles/worker-base/cron/jobs.json") == "/home/u/.hermes/profiles/worker-base"


def test_a_not_found_pause_is_not_treated_as_success(tmp_path, monkeypatch):
    """The CLI exits 0 while printing 'not found'. Treating that as success would record a
    job as paused that is still failing — the exact silent hole this fix closes."""
    mod = _load()

    class P:
        returncode = 0
        stdout = "Failed to pause job: Job with ID or name 'x' not found."
        stderr = ""

    monkeypatch.setattr(mod.subprocess, "run",
                        lambda *a, **k: P())
    ok, detail = mod.pause_job("/usr/bin/hermes", "x")
    assert ok is False, "a 'not found' result was accepted as a successful pause"


def test_load_jobs_records_the_owning_store(tmp_path):
    mod = _load()
    home = tmp_path / "profiles" / "worker-base"
    (home / "cron").mkdir(parents=True)
    p = home / "cron" / "jobs.json"
    p.write_text(json.dumps({"jobs": [{"id": "j1", "name": "n1", "enabled": True}]}))
    jobs = mod.load_jobs([str(p)])
    assert jobs["j1"]["hermes_home"] == str(home), (
        f"store not recorded, so the pause cannot target it: {jobs}")