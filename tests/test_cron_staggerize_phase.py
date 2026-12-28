#!/usr/bin/env python3
"""TDD spec for the PHASE mode of cron fire-time staggering.

Iteration 1 wrapped each job in `stagger.sh` (`sleep N; exec cmd`). Measured on
CobradorWave 2026-10-11 that REMOVED the 12-way `bulk-serial.sh` flock convoy
but did NOT lower the fork count at the boundary — it raised it, 65 -> 80,
because the shim's own bash+sleep forks in the boundary second. The delay moved
the payload, not the fork.

Phase mode fixes that: it rewrites the crontab MINUTE field itself, so the fork
is spread and **no extra process is created at all**.

    */5  ->  3-59/5      (fires at 3,8,13,... — still every 5 minutes)

`<start>-59/<step>` is standard Vixie/cronie syntax and is byte-equivalent to
`*/<step>` when start == 0, so phase-0 jobs are left untouched and at least one
entry per group keeps the original :00 cadence.
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from scripts.fleet import cron_staggerize as cs  # noqa: E402


class PhaseAssignment(unittest.TestCase):
    def test_phase_zero_keeps_the_original_field(self):
        # A phase-0 job must not be rewritten: `*/5` == `0-59/5` already, and a
        # no-op keeps the diff (and the idempotency surface) minimal.
        for step in (2, 3, 5, 10, 15, 30):
            self.assertEqual(
                cs.phase_minute(f"*/{step}", 0), f"*/{step}",
                f"step={step} phase=0 must be a no-op")

    def test_nonzero_phase_produces_a_range_step_field(self):
        self.assertEqual(cs.phase_minute("*/5", 3), "3-59/5")
        self.assertEqual(cs.phase_minute("*/10", 7), "7-59/10")

    def test_shifted_field_still_fires_every_step_minutes(self):
        for step in (2, 3, 5, 10, 15, 30):
            for phase in range(step):
                field = cs.phase_minute(f"*/{step}", phase)
                got = cs.expand_minute_field(field)
                self.assertEqual(got, sorted(range(phase, 60, step)),
                                 f"*/{step} phase={phase} -> {field}")
                # every minute in the field sits at the SAME phase
                self.assertEqual({m % step for m in got}, {phase})
                # the cadence is exactly `step` minutes
                if len(got) > 1:
                    self.assertEqual({b - a for a, b in zip(got, got[1:])}, {step})

    def test_phase_is_deterministic_and_spreads_a_group(self):
        cmds = [f"/usr/bin/python3 /opt/job{i}.py --once" for i in range(12)]
        phases = [cs.phase_index(c, 5) for c in cmds]
        self.assertEqual(phases, [cs.phase_index(c, 5) for c in cmds])
        self.assertEqual(set(phases), {0, 1, 2, 3, 4})       # all phases used
        worst = max(phases.count(p) for p in set(phases))
        self.assertLessEqual(worst, 6, "12 jobs over 5 phases must not clump")

    def test_phase_depends_only_on_identity_not_on_the_minute_field(self):
        a = cs.phase_index("/opt/x.py", 5)
        b = cs.phase_index("/opt/x.py", 5)
        self.assertEqual(a, b)


class Phaseize(unittest.TestCase):
    def test_step_entries_move_and_cadence_is_preserved(self):
        text = ("*/5 * * * * /opt/a.py\n"
                "*/5 * * * * /opt/b.py\n"
                "*/5 * * * * /opt/c.py\n")
        new, n, det = cs.phaseize(text)
        self.assertEqual(n, 3)
        lines = [l for l in new.splitlines() if l.strip()]
        for line in lines:
            minute = line.split()[0]
            self.assertRegex(minute, r"^(?:\*/5|\d+-59/5)$")
            got = cs.expand_minute_field(minute)
            self.assertEqual({b - a for a, b in zip(got, got[1:])}, {5},
                             f"{minute} is no longer a 5-minute cadence")
            self.assertLessEqual(max(got), 59)
        # at most one of the three may stay on */5 (phase 0)
        self.assertLessEqual(sum(1 for l in lines if l.split()[0] == "*/5"), 1)

    def test_hour_pinned_periodic_entries_are_still_spread(self):
        # `*/5 2 * * *` fires 12x inside hour 2 — it shares those boundaries
        # with the all-day */5 crowd, so it is spread too (period 300s).
        text = "".join(f"*/5 2 * * * /opt/nightly{i}.py\n" for i in range(6))
        out, n, _ = cs.phaseize(text)
        self.assertEqual(n, 6)
        minutes = [l.split()[0] for l in out.splitlines() if l.strip()]
        self.assertNotEqual(minutes, ["*/5"] * 6)
        for line in out.splitlines():
            if not line.strip():
                continue
            fields = line.split()
            got = cs.expand_minute_field(fields[0])
            self.assertEqual({b - a for a, b in zip(got, got[1:])}, {5})
            self.assertEqual(fields[1], "2", "hour field must not be touched")

    def test_idempotent(self):
        text = "*/5 * * * * /opt/a.py\n*/10 * * * * /opt/b.py\n"
        once, n1, _ = cs.phaseize(text)
        twice, n2, _ = cs.phaseize(once)
        self.assertEqual(n1, 2)
        self.assertEqual(once, twice, "phase projection must be a fixed point")
        self.assertEqual(n2, 2)

    def test_already_phased_field_joins_its_group_and_stays_a_fixed_point(self):
        # An already-phased entry must be COUNTED in its group, otherwise a
        # second pass would re-rank the remaining phase-0 entries and the
        # projection would never converge (this was a real bug: pass 1 had 10
        # `*/5` members, pass 2 only the 2 that stayed on phase 0).
        text = ("3-59/5 * * * * /opt/a.py\n"
                "*/5 * * * * /opt/b.py\n"
                "*/5 * * * * /opt/c.py\n")
        once, n1, _ = cs.phaseize(text)
        twice, n2, _ = cs.phaseize(once)
        self.assertEqual(n1, 3, "the pre-phased entry is part of the group")
        self.assertEqual(n2, 3)
        self.assertEqual(once, twice, "mixed input must reach a fixed point")
        # the phase-0 entries still fire every 5 minutes
        for line in once.splitlines():
            if line.strip():
                got = cs.expand_minute_field(line.split()[0])
                self.assertEqual({b - a for a, b in zip(got, got[1:])}, {5})

    def test_unwraps_the_iteration_1_shim_before_reprojecting(self):
        # The node currently carries the shim wrappers; phase mode must replace
        # them, not nest inside them.
        wrapped = ("*/5 * * * * /home/x/.hermes/scripts/stagger.sh --name bulk-serial.sh-87cb294e "
                   "--window 150 -- /usr/bin/python3 /opt/a.py --once\n")
        out, n, _ = cs.phaseize(wrapped)
        self.assertNotIn("stagger.sh", out)
        self.assertNotIn("--window", out)
        self.assertIn("/usr/bin/python3 /opt/a.py --once", out)
        self.assertEqual(n, 1)

    def test_hourly_entries_on_minute_zero_are_spread(self):
        text = ("0 * * * * /opt/a.py\n"
                "0 * * * * /opt/b.py\n"
                "0 * * * * /opt/c.py\n")
        new, n, det = cs.phaseize(text)
        self.assertEqual(n, 3)
        minutes = [int(l.split()[0]) for l in new.splitlines() if l.strip()]
        self.assertNotEqual(minutes, [0, 0, 0])
        self.assertTrue(all(0 <= m < 60 for m in minutes))

    def test_author_chosen_offboundary_minute_is_left_alone(self):
        text = "13 * * * * /opt/a.py\n37 * * * * /opt/b.py\n"
        out, n, _ = cs.phaseize(text)
        self.assertEqual(out, text)
        self.assertEqual(n, 0)

    def test_daily_and_weekly_one_shots_are_untouched(self):
        # A pinned day/month/weekday means the entry fires alone, however often
        # — a delay or a phase shift would only move it for no gain.
        text = ("0 4 * * * /opt/backup.sh\n"
                "30 3 * * 0 /opt/weekly.sh\n"
                "*/5 2 15 * * /opt/monthly.py\n"
                "*/5 2 * 3 * /opt/march.py\n")
        out, n, _ = cs.phaseize(text)
        self.assertEqual(out, text)
        self.assertEqual(n, 0)

    def test_env_comments_and_blanks_preserved(self):
        text = ("MAILTO=root\n"
                "# a comment\n"
                "\n"
                "*/5 * * * * /opt/a.py # trailing comment\n")
        out, n, _ = cs.phaseize(text)
        self.assertEqual(n, 1)
        self.assertIn("MAILTO=root", out)
        self.assertIn("# a comment", out)
        self.assertIn("# trailing comment", out)
        self.assertTrue(out.endswith("\n"))

    def test_unparseable_minute_is_untouched(self):
        text = "5,10,15 * * * * /opt/a.py\n"
        out, n, _ = cs.phaseize(text)
        self.assertEqual(out, text)
        self.assertEqual(n, 0)

    def test_group_phases_are_evenly_distributed(self):
        lines = [f"*/5 * * * * /opt/job{i}.py\n" for i in range(10)]
        new, n, _ = cs.phaseize("".join(lines))
        self.assertEqual(n, 10)
        firsts = [int(l.split()[0].split("-")[0]) if l.split()[0] != "*/5" else 0
                  for l in new.splitlines() if l.strip()]
        counts = {p: firsts.count(p) for p in set(firsts)}
        self.assertLessEqual(max(counts.values()), 4,
                             f"clumped phases: {counts}")


class CliPhaseMode(unittest.TestCase):
    def test_cli_phase_mode_rewrites_a_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "crontab"
            out = Path(td) / "out"
            src.write_text("*/5 * * * * /opt/a.py\n*/5 * * * * /opt/b.py\n")
            r = subprocess.run(
                [sys.executable, str(REPO / "scripts" / "fleet" / "cron_staggerize.py"),
                 "--mode", "phase", "--in", str(src), "--out", str(out)],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("phase", r.stdout.lower())
            body = out.read_text()
            self.assertNotIn("stagger.sh", body)
            self.assertEqual(len([l for l in body.splitlines() if l.strip()]), 2)


if __name__ == "__main__":
    unittest.main()
