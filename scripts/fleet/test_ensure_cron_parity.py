#!/usr/bin/env python3
"""ensure_cron.py parity-warning contract (card t_d2138f4f, review round 2).

Roles 11/24/29 now fail their converge when an ensure_cron registration cannot
resolve its script::

    failed_when: (rc != 0) or ('WARN script' in stderr)

That hardening is only correct because ensure_cron deliberately keeps the
parity problem a SOFT warning: exit 0, ``WARN script ...`` on STDERR. This test
pins that behaviour so a future refactor of ensure_cron (e.g. moving the WARN
to stdout, or exiting non-zero) is caught as the breaking change it is for the
roles' failed_when expressions.

Hermetic: runs against a temp home and ``--hermes-bin true``.
"""
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ENSURE_CRON = REPO / "scripts" / "governance" / "ensure_cron.py"


def _run(home: Path, script: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ENSURE_CRON), "--name", "parity-test",
         "--script", script, "--schedule", "*/5 * * * *", "--deliver", "local",
         "--create-if-missing", "--hermes-bin", "true", "--hermes-home", str(home)],
        capture_output=True, text=True, check=False)


def test_unresolvable_script_is_a_soft_warn_on_stderr_with_rc_zero(tmp_path):
    home = tmp_path / "hermes"
    (home / "scripts").mkdir(parents=True)

    r = _run(home, "nope.sh")

    assert r.returncode == 0, (
        f"ensure_cron must keep the parity problem a soft warning (exit 0); "
        f"got rc={r.returncode}, stderr={r.stderr!r}")
    assert "WARN script" in r.stderr, (
        f"roles' failed_when matches 'WARN script' on STDERR; got stderr={r.stderr!r}, "
        f"stdout={r.stdout!r}")
    assert "WARN-script-unresolvable" in r.stdout, (
        f"the actions line on stdout must carry the warning too; got {r.stdout!r}")
    # the contract the roles encode
    assert (r.returncode != 0) or ("WARN script" in r.stderr)


def test_resolvable_script_registers_without_warning(tmp_path):
    home = tmp_path / "hermes"
    (home / "scripts").mkdir(parents=True)
    (home / "scripts" / "ok.sh").write_text("#!/bin/sh\nexit 0\n")

    r = _run(home, "ok.sh")

    assert r.returncode == 0, r.stderr
    assert "WARN" not in r.stderr, r.stderr
    assert "WARN" not in r.stdout, r.stdout


if __name__ == "__main__":
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        h = Path(td) / "hermes"
        (h / "scripts").mkdir(parents=True)
        res = _run(h, "nope.sh")
        print(f"rc={res.returncode}\nstdout: {res.stdout.strip()!r}\nstderr: {res.stderr.strip()!r}")
        print(f"role failed_when would FAIL the task: "
              f"{res.returncode != 0 or 'WARN script' in res.stderr}")
