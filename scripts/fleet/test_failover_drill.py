#!/usr/bin/env python3
"""Tests for failover_drill (ADR-012/014)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("fd", HERE / "failover_drill.py")
fd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fd)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def hb(node, ts):
    return {"node": node, "ts": ts}


def main():
    now = 2_000_000_000
    # two live nodes -> leader a, successor b after a dies
    v = fd.drill({"a": hb("a", now), "b": hb("b", now)}, now)
    check("takeover", v["ok"] is True and v["leader"] == "a" and v["successor"] == "b")
    # single node -> cannot drill
    v = fd.drill({"a": hb("a", now)}, now)
    check("single_skip", v["ok"] is False)
    # empty -> skip
    check("empty_skip", fd.drill({}, now)["ok"] is False)
    # three nodes -> successor is next deterministic id
    v = fd.drill({"a": hb("a", now), "b": hb("b", now), "c": hb("c", now)}, now)
    check("three_successor", v["successor"] == "b")
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
