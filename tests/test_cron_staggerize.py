#!/usr/bin/env python3
"""TDD spec for the cron fire-time governor (cron_staggerize.py + stagger.sh).

The bug this fixes is a SCHEDULE bug, not a hog: ~28 crontab entries in this
fleet share `*/5`, `*/10`, `*/15`, `*/30` or `0 * * * *`, so every 5-minute
boundary forks all of them in the same second. On a 7 GiB 4-core node that
burst is what turns into swap churn and `/proc/pressure/io full avg10` of 20%+.

The fix must be deterministic (no clock, no per-run randomness) so it is
testable and so a job keeps a stable phase across runs and restarts.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts.fleet import cron_staggerize as cs  # noqa: E402

SHIM = REPO / "scripts" / "fleet" / "stagger.sh"
# The path the applier would install on a node; only used as a string in the
# rewritten command line, so it does not need to exist.
SHIM_UNDER_TEST = "/home/x/.hermes/scripts/stagger.sh"


class OffsetMath(unittest.TestCase):
    def test_offset_is_deterministic_and_in_range(self):
        for name in ("alpha", "beta", "attribution_burn_guard.py", "x" * 80):
            for window in (1, 7, 60, 150, 300):
                off = cs.job_offset(name, window)
                self.assertEqual(off, cs.job_offset(name, window))
                self.assertGreaterEqual(off, 0)
                self.assertLess(off, window)

    def test_offset_window_one_is_zero(self):
        self.assertEqual(cs.job_offset("anything", 1), 0)

    def test_offset_matches_sha256_first_8_hex(self):
        # The shell shim computes the offset with sha256sum + cut -c1-8, so the
        # python side must use exactly the same digest window or the two
        # implementations silently disagree (a contract, hence an assertion).
        name = "attribution_burn_guard.py-3f9a2c11"
        expect = int(hashlib.sha256(name.encode()).hexdigest()[:8], 16) % 150
        self.assertEqual(cs.job_offset(name, 150), expect)

    def test_offset_spreads_jobs_across_the_window(self):
        # 26 aligned */5 jobs is the measured fleet shape. A well-spread hash
        # puts them ~1 per 6 s instead of all in one second.
        names = [f"/home/x/.hermes/scripts/job{i}.py >> /dev/null 2>&1" for i in range(26)]
        window = 150
        buckets = [0] * 10
        for n in names:
            buckets[cs.job_offset(n, window) * 10 // window] += 1
        self.assertLessEqual(max(buckets), 9, f"clustered: {buckets}")
        self.assertGreaterEqual(len([b for b in buckets if b]), 6, f"too flat: {buckets}")


class PeriodDerivation(unittest.TestCase):
    def test_minute_field_to_period(self):
        cases = {
            "*": 60,
            "*/2": 120,
            "*/5": 300,
            "*/10": 600,
            "*/15": 900,
            "*/30": 1800,
            "0": 3600,
            "5": 3600,
            "13": 3600,
            "1-59/2": 120,
            "0-30/10": 600,
        }
        for minute, expect in cases.items():
            self.assertEqual(cs.period_seconds(minute, "*"), expect, minute)

    def test_fixed_hour_job_is_daily(self):
        self.assertEqual(cs.period_seconds("0", "*/6"), 21600)
        self.assertEqual(cs.period_seconds("30", "3"), 86400)
        self.assertEqual(cs.period_seconds("17", "4"), 86400)

    def test_unknown_minute_field_yields_none(self):
        for minute in ("", "mon", "5,10", "junk"):
            self.assertIsNone(cs.period_seconds(minute, "*"), minute)

    def test_jitter_window_is_half_the_period_capped(self):
        self.assertEqual(cs.jitter_window(60), 30)
        self.assertEqual(cs.jitter_window(120), 60)
        self.assertEqual(cs.jitter_window(300), 150)
        self.assertEqual(cs.jitter_window(600), 300)
        self.assertEqual(cs.jitter_window(1800), 300)
        self.assertEqual(cs.jitter_window(86400), 300)
        self.assertEqual(cs.jitter_window(1), 1)


class StaggerizeTransform(unittest.TestCase):
    SHIM = "/home/x/.hermes/scripts/stagger.sh"
    LINE = "*/5 * * * * /home/fleet/.hermes/scripts/bulk-serial.sh /bin/sh -c 'foo' >> /tmp/x.log 2>&1"

    def test_periodic_job_gets_wrapped(self):
        out, changed, info = cs.staggerize(self.LINE + "\n", self.SHIM)
        self.assertEqual(changed, 1)
        self.assertTrue(out.startswith("*/5 * * * * " + self.SHIM + " --name "))
        self.assertIn("--window 150", out)
        self.assertIn("-- /home/fleet/.hermes/scripts/bulk-serial.sh", out)
        self.assertIn("'foo' >> /tmp/x.log 2>&1", out)
        self.assertEqual(info[0].window, 150)

    def test_transform_is_idempotent(self):
        once, c1, _ = cs.staggerize(self.LINE + "\n", self.SHIM)
        twice, c2, _ = cs.staggerize(once, self.SHIM)
        self.assertEqual(c1, 1)
        self.assertEqual(c2, 0)
        self.assertEqual(once, twice)

    def test_env_and_comment_and_blank_lines_untouched(self):
        text = (
            "# a comment\n"
            "\n"
            "PATH=/home/fleet/.local/bin:/usr/bin\n"
            "SHELL=/bin/bash\n"
        )
        out, changed, _ = cs.staggerize(text, self.SHIM)
        self.assertEqual(out, text)
        self.assertEqual(changed, 0)

    def test_command_less_line_is_untouched(self):
        line = "0 */6 * * * # Plebeian Market State Backup - Every 6 hours\n"
        out, changed, _ = cs.staggerize(line, self.SHIM)
        self.assertEqual(out, line)
        self.assertEqual(changed, 0)

    def test_off_phase_minute_offsets_are_kept_verbatim(self):
        # The schedule itself must not be rewritten - only the command moves.
        line = "*/2 10-23,0-5 * * * /home/fleet/.hermes/scripts/staggered-dispatch.sh\n"
        out, changed, _ = cs.staggerize(line, self.SHIM)
        self.assertEqual(changed, 1)
        self.assertTrue(out.startswith("*/2 10-23,0-5 * * * "))
        self.assertIn("--window 60", out)

    def test_non_periodic_schedule_is_left_alone(self):
        line = "0 0 24 07 * /bin/true # gateway-restart-1784841871\n"
        out, changed, info = cs.staggerize(line, self.SHIM)
        self.assertEqual(changed, 0, out)
        self.assertEqual(out, line)

    def test_max_jitter_tightens_the_window(self):
        out, _, info = cs.staggerize(self.LINE + "\n", self.SHIM, max_jitter=30)
        self.assertIn("--window 30", out)
        self.assertEqual(info[0].window, 30)

    def test_already_wrapped_different_shim_path_not_double_wrapped(self):
        first, _, _ = cs.staggerize(self.LINE + "\n", self.SHIM)
        second, changed, _ = cs.staggerize(first, "/tmp/other/stagger.sh")
        self.assertEqual(changed, 0)
        self.assertEqual(first, second)

    def test_name_is_stable_and_readable(self):
        _, _, info = cs.staggerize(self.LINE + "\n", self.SHIM)
        self.assertEqual(info[0].name, cs.staggerize(self.LINE + "\n", self.SHIM)[2][0].name)
        self.assertIn("bulk-serial.sh", info[0].name)


class ShimContract(unittest.TestCase):
    def _shim(self, args, env=None):
        e = dict(os.environ)
        e.update(env or {})
        return subprocess.run(
            ["bash", str(SHIM), *args],
            capture_output=True, text=True, env=e, timeout=60,
        )

    def test_print_offset_matches_python_for_many_names(self):
        for name in (*(f"job-{i}" for i in range(25)), "a", "attribution_burn_guard.py-3f9a2c11"):
            for window in (30, 60, 150, 300):
                r = self._shim(["--print-offset", "--name", name, "--window", str(window)])
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(
                    int(r.stdout.strip()), cs.job_offset(name, window),
                    f"shim/python disagree for {name}/{window}",
                )

    def test_window_zero_means_no_sleep(self):
        r = self._shim(["--print-offset", "--name", "x", "--window", "0"])
        self.assertEqual(r.stdout.strip(), "0")

    def test_shim_execs_command_and_propagates_exit_code(self):
        r = self._shim(["--name", "t", "--window", "0", "--", "sh", "-c", "exit 7"])
        self.assertEqual(r.returncode, 7)

    def test_shim_propagates_stdout(self):
        r = self._shim(["--name", "t", "--window", "0", "--", "echo", "hello"])
        self.assertEqual(r.stdout.strip(), "hello")

    def test_shim_records_stagger_line_for_observability(self):
        log = REPO / "evidence" / "stagger" / "_test_stagger.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        if log.exists():
            log.unlink()
        r = self._shim(
            ["--name", "t", "--window", "0", "--", "true"],
            {"STAGGER_LOG": str(log)},
        )
        self.assertEqual(r.returncode, 0)
        self.assertTrue(log.exists())
        self.assertIn("name=t", log.read_text())

    def test_shim_requires_a_command(self):
        r = self._shim(["--name", "t", "--window", "5"])
        self.assertNotEqual(r.returncode, 0)


class CliApplier(unittest.TestCase):
    def test_cli_transforms_a_crontab_file(self):

        src = Path(tempfile.mkdtemp()) / "crontab"
        src.write_text(
            "# comment\n"
            "PATH=/usr/bin:/bin\n"
            "*/5 * * * * /usr/bin/python3 /x/attribution_burn_guard.py scan\n"
            "0 3 * * * /usr/bin/python3 /x/scan.sh\n"
        )
        out = src.parent / "out"
        r = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "fleet" / "cron_staggerize.py"),
             "--mode", "window",
             "--in", str(src), "--out", str(out), "--shim", SHIM_UNDER_TEST],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        body = out.read_text()
        self.assertIn("--name", body)
        self.assertIn("# comment\nPATH=/usr/bin:/bin\n", body)
        self.assertIn("1 job(s) staggered", r.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
