#!/usr/bin/env python3
"""Tests for triage_sweep (report-only stalled-backlog classification)."""
from __future__ import annotations
import importlib.util, time
from pathlib import Path
HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("ts", HERE / "triage_sweep.py")
ts = importlib.util.module_from_spec(spec); spec.loader.exec_module(ts)
PASS = 0
def check(n, c):
    global PASS
    assert c, f"FAIL {n}"; PASS += 1; print("PASS", n)
DAY = 86400
def main():
    now = 2_000_000_000
    rows = [
        {"board":"a","id":"t1","status":"blocked","created_at":now-20*DAY,"title":"old blocked"},
        {"board":"a","id":"t2","status":"triage","created_at":now-15*DAY,"title":"old triage"},
        {"board":"b","id":"t3","status":"todo","created_at":now-3*DAY,"title":"recent"},
        {"board":"b","id":"t4","status":"done","created_at":now-30*DAY,"title":"done"},
        {"board":"b","id":"t5","status":"archived","created_at":now-99*DAY,"title":"arch"},
    ]
    v = ts.classify(rows, now, 14)
    check("count", v["total_stalled"] == 2)          # t1,t2 (t3 recent, t4 done, t5 archived)
    check("by_status", v["by_status"] == {"blocked":1,"triage":1})
    check("by_board", v["by_board"].get("a") == 2)
    check("oldest_order", v["oldest"][0]["id"] == "t1")
    # age filter boundary
    check("age_boundary", ts.classify(rows, now, 2)["total_stalled"] == 3)  # +t3 (older than 2d)
    print(f"\n{PASS} checks passed")
if __name__ == "__main__": main()
