#!/usr/bin/env python3
"""Tests for scripts/governance/ensure_cron.py (D-132 dedupe)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "governance"
EC = HERE / "ensure_cron.py"
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def make_bin(tmp: Path) -> str:
    p = tmp / "hermes"
    log = tmp / "calls.log"
    p.write_text("#!/usr/bin/env python3\n"
                 "import sys, os\n"
                 f"open({str(log)!r},'a').write(' '.join(sys.argv[1:])+'\\n')\n"
                 "sys.exit(0)\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


def write_jobs(home: Path, jobs: list):
    (home / "cron").mkdir(parents=True, exist_ok=True)
    (home / "cron" / "jobs.json").write_text(json.dumps({"jobs": jobs}))


def run(home: Path, binp: str, *extra: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["HERMES_HOME"] = str(home)
    return subprocess.run(
        [sys.executable, str(EC), "--name", "gate-tick", "--script", "gate_tick.py",
         "--schedule", "*/30 * * * *", "--deliver", "local",
         "--hermes-home", str(home), "--hermes-bin", binp, *extra],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def main():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        home = tmp / "home"
        binp = make_bin(tmp)
        jobs = [
            {"id": "aaa", "name": "gate-tick", "schedule": {"display": "0 * * * *"},
             "last_status": "error"},
            {"id": "bbb", "name": "gate-tick", "schedule": {"display": "*/30 * * * *"},
             "last_status": "ok"},
            {"id": "ccc", "name": "gate-tick", "schedule": {"display": "*/30 * * * *"},
             "last_status": "error"},
            {"id": "ddd", "name": "other", "schedule": {"display": "*/30 * * * *"}},
        ]
        write_jobs(home, jobs)
        out = run(home, binp)
        check("dedupe_exit0", out.returncode == 0)
        check("dedupe_removed_two", out.stdout.count("removed:") == 2)
        check("dedupe_kept_bbb", "removed:aaa" in out.stdout and "removed:ccc" in out.stdout
              and "removed:bbb" not in out.stdout)
        calls = (tmp / "calls.log").read_text()
        check("dedupe_used_ids", "cron remove aaa" in calls and "cron remove ccc" in calls)
        check("dedupe_untouched_other",
              json.loads((home / "cron" / "jobs.json").read_text()) is not None)

        # dedupe-only must not create when absent
        home2 = tmp / "home2"
        write_jobs(home2, [{"id": "x", "name": "other",
                            "schedule": {"display": "*/30 * * * *"}}])
        out2 = run(home2, binp)
        check("absent_no_create", "absent" in out2.stdout)

        # create-if-missing creates one
        out3 = run(home2, binp, "--create-if-missing")
        check("create_if_missing", "created" in out3.stdout)

        # --repeat is forwarded to cron create (one-shot reminders)
        home_repeat = tmp / "home_repeat"
        write_jobs(home_repeat, [])
        (tmp / "calls.log").write_text("")
        out_repeat = run(home_repeat, binp, "--create-if-missing", "--repeat", "1")
        calls_repeat = (tmp / "calls.log").read_text()
        check("repeat_create_exit0", out_repeat.returncode == 0)
        check("repeat_forwarded", "cron create" in calls_repeat and "--repeat 1" in calls_repeat)

        # --jitter spreads the schedule deterministically, and the created job
        # records the jittered expression (ADR-003/004 thundering-herd fix).
        import importlib.util
        spec = importlib.util.spec_from_file_location("ec", EC)
        ec = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ec)
        j1 = ec.jitter_schedule("*/15 * * * *", "lkg-snapshot", 5)
        j2 = ec.jitter_schedule("*/15 * * * *", "lkg-snapshot", 5)
        check("jitter_deterministic", j1 == j2)
        check("jitter_step_shape", j1.endswith("/15 * * * *") and j1.split()[0].split("/")[1] == "15")
        check("jitter_step_offset_range", 0 <= int(j1.split()[0].split("/")[0]) < 15)
        check("jitter_fixed_minute_spreads",
              ec.jitter_schedule("0 1 * * *", "nightly-hygiene", 5) != "0 1 * * *")
        check("jitter_bad_schedule_unchanged",
              ec.jitter_schedule("not a cron", "x", 5) == "not a cron")
        check("jitter_off_unchanged",
              ec.jitter_schedule("*/15 * * * *", "x", 0) == "*/15 * * * *")

        home3 = tmp / "home3"
        write_jobs(home3, [])
        (tmp / "calls.log").write_text("")
        out4 = run(home3, binp, "--create-if-missing", "--jitter", "5")
        calls4 = (tmp / "calls.log").read_text()
        check("jitter_create_exit0", out4.returncode == 0)
        check("jitter_applied_on_create", "/30 * * * *" in calls4
              and "*/30 * * * *" not in calls4)

        # --- deploy-time resolution check (card t_a8401ded) ------------------
        # The scheduler resolves a relative `script:` under <hermes-home>/scripts
        # and refuses an absolute path that escapes it. Two roles installed
        # their scripts into ~/.hermes/scripts while the jobs ran from the
        # profile home, so six ENABLED jobs failed every tick with
        # "Script not found" and (deliver=local) nothing was alerted. Converging
        # a job whose script is not resolvable must therefore say so, loudly,
        # at deploy time instead of at 3am.
        home4 = tmp / "home4"
        write_jobs(home4, [])
        out5 = run(home4, binp, "--create-if-missing")
        check("warns_when_script_unresolvable", "WARN" in out5.stdout
              and "gate_tick.py" in out5.stdout,
              )
        (home4 / "scripts").mkdir(parents=True, exist_ok=True)
        (home4 / "scripts" / "gate_tick.py").write_text("#!/usr/bin/env python3\n")
        out6 = run(home4, binp)
        check("silent_when_script_resolvable", "WARN" not in out6.stdout)
        # absolute path outside <home>/scripts is the scheduler's traversal guard
        outside = tmp / "elsewhere" / "gate_tick.py"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text("#!/usr/bin/env python3\n")
        out7 = run(home4, binp, "--script", str(outside))
        check("warns_on_traversal_blocked_path", "WARN" in out7.stdout)

        # --- single-job convergence (2026-10-09) -----------------------------
        # A role that changes a job's script/schedule must be able to converge
        # an EXISTING single job in place (previously it was left untouched).
        home5 = tmp / "home5"
        write_jobs(home5, [{"id": "eee", "name": "gate-tick", "no_agent": True,
                            "script": "gate_tick.py",
                            "schedule": {"display": "0 7 * * *"}}])
        (tmp / "calls.log").write_text("")
        out8 = run(home5, binp)
        calls8 = (tmp / "calls.log").read_text()
        check("single_job_schedule_drift_is_edited", "updated:schedule" in out8.stdout)
        check("single_job_edit_uses_id_and_new_schedule",
              "cron edit eee" in calls8 and "*/30 * * * *" in calls8)

        home6 = tmp / "home6"
        write_jobs(home6, [{"id": "fff", "name": "gate-tick", "no_agent": True,
                            "script": "gate_tick.py",
                            "schedule": {"display": "*/30 * * * *"}}])
        (tmp / "calls.log").write_text("")
        out9 = run(home6, binp)
        calls9 = (tmp / "calls.log").read_text()
        check("single_job_matching_is_present", "present" in out9.stdout)
        check("single_job_matching_no_edit", "cron edit" not in calls9)

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
