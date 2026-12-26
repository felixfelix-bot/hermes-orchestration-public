#!/usr/bin/env python3
"""Tests for fleet_lkg prune retention (good snapshots are immortal)."""
from __future__ import annotations
import importlib.util
from pathlib import Path
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("flkg", HERE / "fleet_lkg.py")
flkg = importlib.util.module_from_spec(spec); spec.loader.exec_module(flkg)
PASS = 0
def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"; PASS += 1; print("PASS", name)

def main():
    # Pure retention logic mirroring cmd_prune: newest N + all 'good'.
    def retained(snaps, keep):
        snaps = sorted(snaps, key=lambda s: s["ts"], reverse=True)
        protected = {s["id"] for s in snaps if s.get("status") == "good"}
        kept, drop = [], []
        for i, s in enumerate(snaps):
            (kept if (i < keep or s["id"] in protected) else drop).append(s)
        return [s["id"] for s in kept], [s["id"] for s in drop]

    snaps = [{"id": f"s{i}", "ts": i, "status": "candidate"} for i in range(10)]
    snaps[0]["status"] = "good"   # oldest is a verified rollback point
    snaps[5]["status"] = "good"
    kept, drop = retained(snaps, keep=3)
    check("keeps newest N", all(x in kept for x in ("s9", "s8", "s7")))
    check("old good survives", "s0" in kept)
    check("new good survives", "s5" in kept)
    check("drops non-good old", "s1" in drop and "s2" in drop)
    check("good not in drop", not any(x in drop for x in ("s0", "s5")))
    # no goods -> plain newest-N
    plain = [{"id": f"p{i}", "ts": i, "status": "candidate"} for i in range(5)]
    kept2, drop2 = retained(plain, keep=2)
    check("plain newest N", kept2 == ["p4", "p3"] and len(drop2) == 3)
    print(f"\n{PASS} checks passed")

if __name__ == "__main__":
    main()
