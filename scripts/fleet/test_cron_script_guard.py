#!/usr/bin/env python3
"""Unit tests for cron_script_guard.py — the enabled-job / missing-script alarm.

Regression for card t_a8401ded: six ENABLED jobs pointed at scripts that lived
only in ``~/.hermes/scripts`` while the scheduler resolves relative ``script:``
under the PROFILE scripts dir, so every tick failed with ``Script not found``
and (deliver=local) nothing was ever alerted. Test #2 is that exact shape.

Hermetic: tmp trees only, no live store, no network. Run:
  python3 -m pytest scripts/fleet/test_cron_script_guard.py -q
or standalone:
  python3 scripts/fleet/test_cron_script_guard.py
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sandbox(tmp: Path):
    """(guard, jobs, scripts_dir, output_dir) with a manager-shaped layout."""
    # Isolate the shared repo dir so a repo that exists on the real host cannot
    # mask a missing-repo finding.
    os.environ["CRON_GUARD_ALT_REPO_DIR"] = str(tmp / "_no_shared_repos")
    guard = _load("cron_script_guard")
    scripts_dir = tmp / "profiles" / "manager" / "scripts"
    scripts_dir.mkdir(parents=True)
    output_dir = tmp / "profiles" / "manager" / "cron" / "output"
    output_dir.mkdir(parents=True)
    jobs = tmp / "cron" / "jobs.json"
    return guard, jobs, scripts_dir, output_dir


def _write_jobs(path: Path, *jobs):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"jobs": list(jobs)}))


def _job(**kw):
    base = {"id": "deadbeef", "name": "unit-job", "script": "unit.sh",
            "enabled": True, "deliver": "local",
            "schedule": {"kind": "cron", "display": "*/15 * * * *"}}
    base.update(kw)
    return base


def _write_output(output_dir: Path, job_id: str, ts: str, body: str):
    d = output_dir / job_id
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{ts}.md").write_text(body)


# --------------------------------------------------------------------------
# 1. healthy job (script installed where the scheduler looks) => silent
# --------------------------------------------------------------------------
def test_installed_script_is_silent(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    (scripts_dir / "unit.sh").write_text("#!/bin/bash\nexit 0\n")
    _write_jobs(jobs, _job())
    items = guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir)
    assert items == []
    assert guard.render(items) == ""


# --------------------------------------------------------------------------
# 2. t_a8401ded regression: script exists in ~/.hermes/scripts, NOT in the
#    profile scripts dir => must be reported (silent failure otherwise)
# --------------------------------------------------------------------------
def test_script_only_in_fleet_dir_is_reported(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    fleet_dir = tmp_path / "scripts"
    fleet_dir.mkdir()
    (fleet_dir / "review-loop-detect.sh").write_text("#!/bin/bash\nexit 0\n")
    _write_jobs(jobs, _job(id="76edc08b6e8f", name="review-loop-detect",
                           script="review-loop-detect.sh"))
    _write_output(out_dir, "76edc08b6e8f", "2026-09-23_08-46-23",
                  "# Cron Job: review-loop-detect\n\n**Status:** script failed\n\n"
                  "Script not found: %s\n" % (scripts_dir / "review-loop-detect.sh"))
    items = guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir)
    assert len(items) == 1
    it = items[0]
    assert it["job"] == "review-loop-detect"
    assert "script missing" in it["problem"]
    assert it["evidence"].startswith("Script not found:")
    out = guard.render(items)
    assert "CRON-SCRIPT" in out and "review-loop-detect (76edc08b6e8f" in out


# --------------------------------------------------------------------------
# 3. disabled jobs are not our problem (they do not run, so they cannot fail)
# --------------------------------------------------------------------------
def test_disabled_job_is_ignored(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    _write_jobs(jobs, _job(enabled=False, script="gone.sh"))
    assert guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir) == []


# --------------------------------------------------------------------------
# 4. LLM/prompt jobs carry no script key => ignored
# --------------------------------------------------------------------------
def test_prompt_only_job_is_ignored(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    job = _job()
    job.pop("script")
    job["prompt"] = "summarise something"
    _write_jobs(jobs, job)
    assert guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir) == []


# --------------------------------------------------------------------------
# 5. absolute path escaping the scripts dir is the scheduler's traversal guard
# --------------------------------------------------------------------------
def test_absolute_path_outside_scripts_dir_is_reported(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    outside = tmp_path / "elsewhere" / "thing.sh"
    outside.parent.mkdir()
    outside.write_text("#!/bin/bash\nexit 0\n")
    _write_jobs(jobs, _job(script=str(outside)))
    items = guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir)
    assert len(items) == 1
    assert "outside the scheduler's scripts dir" in items[0]["problem"]


# --------------------------------------------------------------------------
# 6. newest output wins as evidence (oldest failed run must not be quoted)
# --------------------------------------------------------------------------
def test_newest_output_is_the_evidence(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    _write_jobs(jobs, _job(id="abc123", name="flappy"))
    _write_output(out_dir, "abc123", "2026-09-01_00-00-00",
                  "# old\n\n**Status:** script failed\n\nScript not found: /old\n")
    _write_output(out_dir, "abc123", "2026-09-23_08-46-23",
                  "# new\n\n**Status:** script failed\n\nScript not found: /new\n")
    items = guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir)
    assert items[0]["evidence"].endswith("/new")
    assert items[0]["evidence_file"].endswith("2026-09-23_08-46-23.md")


# --------------------------------------------------------------------------
# 7. no output dir / no evidence file => still reported, no crash
# --------------------------------------------------------------------------
def test_missing_output_dir_still_reports(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    _write_jobs(jobs, _job(id="nofiles", name="never-ran"))
    items = guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir)
    assert len(items) == 1
    assert items[0]["evidence"] == ""
    assert items[0]["evidence_file"] is None


# --------------------------------------------------------------------------
# 8. unreadable/missing jobs.json => silent, never a crash (no_agent contract)
# --------------------------------------------------------------------------
def test_missing_jobs_file_is_silent(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    assert guard.load_jobs(jobs) == []
    assert guard.render(guard.findings([], scripts_dir, out_dir)) == ""


# --------------------------------------------------------------------------
# 9. t_d2138f4f regression: the guard must audit the store of the home that RUNS
#    it. Hard-coding the manager PROFILE dir (the shape up to 2026-09-25) made it
#    read a jobs.json that does not exist on a host whose cron home is the
#    default home: it printed nothing while three ENABLED jobs failed every tick.
# --------------------------------------------------------------------------
def test_defaults_follow_hermes_home_env(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    (home / "scripts").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("CRON_GUARD_JOBS", raising=False)
    monkeypatch.delenv("CRON_GUARD_SCRIPTS_DIR", raising=False)
    monkeypatch.delenv("CRON_GUARD_OUTPUT_DIR", raising=False)
    guard = _load("cron_script_guard")
    assert guard.JOBS == home / "cron" / "jobs.json"
    assert guard.SCRIPTS_DIR == home / "scripts"
    assert guard.OUTPUT_DIR == home / "cron" / "output"


def test_defaults_fall_back_to_the_default_home(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.delenv("CRON_GUARD_JOBS", raising=False)
    monkeypatch.delenv("CRON_GUARD_SCRIPTS_DIR", raising=False)
    monkeypatch.delenv("CRON_GUARD_OUTPUT_DIR", raising=False)
    guard = _load("cron_script_guard")
    assert guard.JOBS == Path.home() / ".hermes" / "cron" / "jobs.json"
    assert guard.SCRIPTS_DIR == Path.home() / ".hermes" / "scripts"
    assert "profiles/manager" not in str(guard.SCRIPTS_DIR)


def test_default_dirs_report_an_unresolvable_enabled_job(tmp_path, monkeypatch):
    """End-to-end over the module's own defaults: a job whose script lives only
    in the manager profile dir is reported, not silently ignored."""
    home = tmp_path / "hermes"
    (home / "scripts").mkdir(parents=True)
    (home / "profiles" / "manager" / "scripts").mkdir(parents=True)
    (home / "profiles" / "manager" / "scripts" / "unit.sh").write_text("#!/bin/bash\n")
    _write_jobs(home / "cron" / "jobs.json", _job(script="unit.sh"))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("CRON_GUARD_JOBS", raising=False)
    guard = _load("cron_script_guard")
    items = guard.findings(guard.load_jobs(guard.JOBS), guard.SCRIPTS_DIR, guard.OUTPUT_DIR)
    assert len(items) == 1
    assert "script missing" in items[0]["problem"]


# --------------------------------------------------------------------------
# 9. FLEET-MIGRATION REGRESSION (2026-10-13): a script that EXISTS and resolves
#    fine, but whose referenced repo was never migrated to this node. The job
#    runs, produces "data file missing <path>", and (deliver=origin) delivers a
#    confusing alarm to the operator. A resolving script is NOT enough — the
#    repo the script reads must be on this node too.
# --------------------------------------------------------------------------
def test_enabled_job_with_missing_repo_dependency_is_reported(tmp_path):
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    (scripts_dir / "unit.sh").write_text(
        '#!/usr/bin/env bash\nexec python3 "$HOME/repos/ghost-repo/data/inner.py"\n')
    _write_jobs(jobs, _job(id="aa11bb22cc33", name="repo-reading-job", script="unit.sh",
                           deliver="origin"))
    # $HOME here is the sandbox tmp; ghost-repo exists nowhere under it.
    items = guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir, home=tmp_path)
    report = [x for x in items if x.get("kind") == "cron-repo-dependency"]
    assert len(report) == 1, f"expected one repo-dependency finding, got {items}"
    it = report[0]
    assert it["job"] == "repo-reading-job"
    assert "ghost-repo" in it["problem"]
    out = guard.render(items)
    assert "CRON-REPO" in out and "repo-reading-job" in out
    assert "ghost-repo" in out


def test_repo_dependency_present_is_silent(tmp_path):
    """The same job is quiet once the repo exists on this node."""
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    (scripts_dir / "unit.sh").write_text(
        '#!/usr/bin/env bash\nexec python3 "$HOME/repos/real-repo/data/inner.py"\n')
    (tmp_path / "repos" / "real-repo" / "data").mkdir(parents=True)
    _write_jobs(jobs, _job(script="unit.sh"))
    items = guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir, home=tmp_path)
    assert [x for x in items if x.get("kind") == "cron-repo-dependency"] == []


def test_repo_names_are_not_read_from_prose(tmp_path):
    """A script that merely mentions 'repos/ checkout.' in a comment must not
    invent a dependency named 'checkout' (false positive seen 2026-10-13)."""
    guard, jobs, scripts_dir, out_dir = _sandbox(tmp_path)
    (scripts_dir / "unit.sh").write_text(
        "#!/usr/bin/env bash\n# prefer the repos/ checkout. otherwise skip\nexit 0\n")
    _write_jobs(jobs, _job(script="unit.sh"))
    items = guard.findings(guard.load_jobs(jobs), scripts_dir, out_dir, home=tmp_path)
    assert items == []


if __name__ == "__main__":
    import inspect
    import os
    import sys
    import tempfile

    class _MonkeyPatch:
        """Minimal stand-in so the pytest-style tests also run standalone."""

        def __init__(self):
            self._saved = []

        def setenv(self, key, value):
            self._saved.append((key, os.environ.get(key)))
            os.environ[key] = str(value)

        def delenv(self, key, raising=True):  # noqa: ARG002
            self._saved.append((key, os.environ.get(key)))
            os.environ.pop(key, None)

        def undo(self):
            while self._saved:
                key, value = self._saved.pop()
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    fails = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        with tempfile.TemporaryDirectory() as td:
            mp = _MonkeyPatch()
            try:
                if len(inspect.signature(fn).parameters) >= 2:
                    fn(Path(td), mp)
                else:
                    fn(Path(td))
                print(f"PASS {name}")
            except AssertionError as exc:
                fails += 1
                print(f"FAIL {name}: {exc}")
            except Exception as exc:  # noqa: BLE001
                fails += 1
                print(f"ERROR {name}: {type(exc).__name__}: {exc}")
            finally:
                mp.undo()
    sys.exit(1 if fails else 0)
