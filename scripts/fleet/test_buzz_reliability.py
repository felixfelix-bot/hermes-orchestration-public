#!/usr/bin/env python3
"""Tests for buzz_reliability gate (ADR-015)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("br", HERE / "buzz_reliability.py")
br = importlib.util.module_from_spec(spec)
spec.loader.exec_module(br)
PASS = 0
DAY = 86400


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    now = 2_000_000_000
    # not started
    check("not_started", br.gate({"window_start": None}, now)["pass"] is False)
    # window still open
    st = {"window_start": now - 3 * DAY, "window_days": 14, "messages": 10, "missed": 0}
    check("window_open", br.gate(st, now)["pass"] is False)
    # complete + clean + enough messages -> pass
    st = {"window_start": now - 15 * DAY, "window_days": 14, "messages": 10, "missed": 0}
    check("pass", br.gate(st, now)["pass"] is True)
    # complete but misses -> fail
    st = {"window_start": now - 15 * DAY, "window_days": 14, "messages": 10, "missed": 2}
    check("missed_fails", br.gate(st, now)["pass"] is False)
    # complete but too few messages -> fail
    st = {"window_start": now - 15 * DAY, "window_days": 14, "messages": 1, "missed": 0}
    check("too_few_fails", br.gate(st, now)["pass"] is False)
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
