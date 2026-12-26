#!/usr/bin/env python3
"""Tests for router_lease (ADR-014) — deterministic election + staleness."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("router_lease", HERE / "router_lease.py")
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def hb(node, ts):
    return {"node": node, "ts": ts}


def main():
    now = 1_000_000
    # deterministic: smallest id wins
    check("smallest_wins", rl.resolve({"node-a": hb("node-a", now),
                                       "node-b": hb("node-b", now),
                                       "node-c": hb("node-c", now)}, now) == "node-a")
    # stale heartbeats excluded
    check("stale_excluded", rl.resolve({"node-a": hb("node-a", now - 9999),
                                        "node-b": hb("node-b", now)}, now) == "node-b")
    # all stale -> None
    check("all_stale_none", rl.resolve({"node-a": hb("node-a", 1)}, now) is None)
    # empty -> None
    check("empty_none", rl.resolve({}, now) is None)
    # winner is stable/order-independent
    a = rl.resolve({"z": hb("z", now), "a": hb("a", now), "m": hb("m", now)}, now)
    b = rl.resolve({"m": hb("m", now), "z": hb("z", now), "a": hb("a", now)}, now)
    check("order_independent", a == b == "a")
    # custom stale window
    check("custom_stale", rl.resolve({"a": hb("a", now - 200), "b": hb("b", now)},
                                     now, stale=300) == "a")
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
