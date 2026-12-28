#!/usr/bin/env python3
"""Tests for the preemptive top-up hint in funding_price_watch.py (D-138/D-140)."""
from __future__ import annotations

import importlib.util
import sqlite3
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "fpw", ROOT / "scripts" / "fleet" / "funding_price_watch.py")
fpw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fpw)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "usage.db"
        c = sqlite3.connect(db)
        c.execute("CREATE TABLE kalman_samples "
                  "(key TEXT, ts REAL, exhausts_in_hours REAL, will_exhaust INT)")
        c.executemany("INSERT INTO kalman_samples VALUES (?,?,?,?)", [
            ("near", 100.0, 3.0, 1),     # exhausts in 3h -> alert
            ("far", 100.0, 100.0, 1),    # 100h -> no alert
            ("ok", 100.0, None, 0),      # no prediction -> no alert
            ("stale", 50.0, 1.0, 1),     # older snapshot, superseded
            ("stale", 200.0, 48.0, 1),   # latest snapshot: 48h -> no alert
        ])
        c.commit()
        c.close()
        fpw.USAGE_DB = db

        near = fpw._near_exhaustion(24.0)
        check("near_detected", near.get("near") == 3.0)
        check("far_excluded", "far" not in near)
        check("no_prediction_excluded", "ok" not in near)
        check("latest_snapshot_wins", "stale" not in near)
        check("horizon_widens", "stale" in fpw._near_exhaustion(60.0))

    # unreadable DB must not raise
    fpw.USAGE_DB = Path("/nonexistent/usage.db")
    check("unreadable_returns_empty", fpw._near_exhaustion(24.0) == {})

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
