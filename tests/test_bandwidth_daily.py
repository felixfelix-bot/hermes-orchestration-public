#!/usr/bin/env python3
"""Tests for bandwidth_meter.daily_breakdown (Phase V0.2)."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "bm", ROOT / "scripts" / "fleet" / "bandwidth_meter.py")
bm = importlib.util.module_from_spec(spec)
sys.modules["bm"] = bm
spec.loader.exec_module(bm)


def _mk(db: Path):
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE samples (ts REAL, host TEXT, scope TEXT, name TEXT, rx INTEGER, tx INTEGER)")
    return c


def test_daily_breakdown_groups_iface_days(tmp_path):
    db = tmp_path / "b.db"
    c = _mk(db)
    base = datetime(2024, 1, 1, 12, 0, 0).timestamp()  # local noon: +1h stays same day
    c.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)", (base, "h", "iface", "wlp58s0", 100, 50))
    c.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)", (base + 3600, "h", "iface", "wlp58s0", 200, 0))
    c.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)", (base + 86400, "h", "iface", "wlp58s0", 10, 10))
    c.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)", (base, "h", "service", "syncthing", 999, 0))
    c.commit()
    c.close()
    out = bm.daily_breakdown(db, days=3, now=base + 90000)
    assert len(out) == 2
    assert out[0]["bytes"] == 350          # 100+50+200
    assert out[1]["bytes"] == 20
