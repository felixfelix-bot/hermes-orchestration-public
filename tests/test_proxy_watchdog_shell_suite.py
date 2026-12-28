#!/usr/bin/env python3
"""F3.3 / F3.2 — wire the bash watchdog suite into pytest so it cannot rot.

`pytest.ini` collects `test_*.py` only, so `test_proxy_watchdog_no_bare_spawn.sh`
was run by hand and would silently rot. This wrapper runs it (for BOTH copies of
the watchdog) and asserts the two copies stay byte-identical.
"""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "tests" / "test_proxy_watchdog_no_bare_spawn.sh"
COPIES = (
    ROOT / "scripts" / "fleet" / "proxy_watchdog.sh",
    ROOT / "state" / "manager" / "scripts" / "proxy-watchdog.sh",
)


def test_both_watchdog_copies_are_byte_identical():
    digests = {p: hashlib.md5(p.read_bytes()).hexdigest() for p in COPIES}
    assert len(set(digests.values())) == 1, digests


def test_watchdog_shell_suite_is_green_for_both_copies():
    for copy in COPIES:
        env = dict(os.environ, WATCHDOG_SCRIPT=str(copy))
        proc = subprocess.run(["bash", str(SUITE)], capture_output=True,
                              text=True, env=env, timeout=300)
        assert proc.returncode == 0, f"{copy}:\n{proc.stdout}\n{proc.stderr}"
