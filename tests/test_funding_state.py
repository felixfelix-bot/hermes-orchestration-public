#!/usr/bin/env python3
"""Tests for router_state funding bench idempotency (D-138, flap fix)."""
from __future__ import annotations

import importlib.util
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"
spec = importlib.util.spec_from_file_location("rs_fund_test", ENG / "router_state.py")
rs = importlib.util.module_from_spec(spec)
sys.modules["rs_fund_test"] = rs
spec.loader.exec_module(rs)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def _events(p: Path) -> int:
    try:
        return len([l for l in p.read_text().splitlines() if l.strip()])
    except Exception:
        return 0


def main():
    with tempfile.TemporaryDirectory() as d:
        ev = Path(d) / "funding_events.jsonl"
        rs.FUNDING_EVENTS = ev
        rs.provider_health.clear()

        rs.mark_unfunded("deepinfra")
        check("first_bench_event", _events(ev) == 1)
        check("benched", rs.is_provider_funded("deepinfra") is False)

        # Re-benching an already-benched lane must not append another event.
        rs.mark_unfunded("deepinfra")
        rs.mark_unfunded("deepinfra")
        check("idempotent_no_dup_events", _events(ev) == 1)

        # After a real re-funding, a new bench is a new event.
        rs.mark_funded("deepinfra")
        rs.mark_unfunded("deepinfra")
        check("rebench_after_fund_events", _events(ev) == 2)

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
