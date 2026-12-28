"""Tests for the compression cost-ratio Kalman governor hardening (2026-09-20).

The governor's Kalman degenerated to x~4.5e-260 because api_calls.task_type was
NULL, so compute_ratio() always fed it a constant 0. These tests pin the guards:
non-finite/out-of-range input is ignored or clamped, a dead filter resets, and an
empty/classifiable-free window is reported unmeasurable instead of as a 0 ratio.
"""
import importlib.util
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "ccg", ROOT / "scripts" / "engine" / "compression_cost_governor.py")
ccg = importlib.util.module_from_spec(spec)
sys.modules["ccg"] = ccg
spec.loader.exec_module(ccg)


def _mkdb(tmp_path):
    db = tmp_path / "zai.db"
    c = sqlite3.connect(db)
    c.execute(
        "CREATE TABLE api_calls (ts REAL, cost_usd REAL, status_code INT, "
        "task_type TEXT, session_id TEXT)"
    )
    c.commit()
    c.close()
    return db


def test_kalman_ignores_nonfinite_and_clamps():
    kf = ccg.CostRatioKalman()
    kf.update(float("nan"))
    kf.update(float("inf"))
    kf.update(None)
    assert 0.0 <= kf.x <= 1.0
    kf.update(5.0)  # out of range -> clamped
    assert 0.0 <= kf.x <= 1.0


def test_kalman_resets_degenerate_state():
    kf = ccg.CostRatioKalman.from_dict({"x": 4.5e-260, "p": 0.02, "n": 1641})
    assert kf.n == 0
    assert 0.0 <= kf.x <= 1.0


def test_update_tracks_measurement_after_reset():
    kf = ccg.CostRatioKalman.from_dict({"x": 4.5e-260, "p": 0.02, "n": 5})
    v = kf.update(0.30)
    assert 0.0 < v <= 1.0
    assert abs(v - 0.30) < 0.5


def test_compute_ratio_unmeasurable_when_empty(tmp_path):
    comp, noncomp, ratio, measurable = ccg.compute_ratio(_mkdb(tmp_path), hours=24)
    assert (comp, noncomp, ratio) == (0.0, 0.0, 0.0)
    assert measurable is False


def test_compute_ratio_measurable_with_classified_rows(tmp_path):
    db = _mkdb(tmp_path)
    now = time.time()
    c = sqlite3.connect(db)
    c.execute("INSERT INTO api_calls VALUES (?,?,?,?,?)",
              (now, 1.0, 200, "compression", "s1"))
    c.execute("INSERT INTO api_calls VALUES (?,?,?,?,?)",
              (now, 3.0, 200, None, "s1"))
    c.commit()
    c.close()
    comp, noncomp, ratio, measurable = ccg.compute_ratio(db, hours=24)
    assert measurable is True
    assert abs(comp - 1.0) < 1e-9 and abs(noncomp - 3.0) < 1e-9
    assert abs(ratio - 0.25) < 1e-9


def test_compute_ratio_ignores_failed_calls(tmp_path):
    db = _mkdb(tmp_path)
    now = time.time()
    c = sqlite3.connect(db)
    c.execute("INSERT INTO api_calls VALUES (?,?,?,?,?)",
              (now, 9.0, 500, "compression", "s1"))  # failure, not counted
    c.commit()
    c.close()
    _comp, _noncomp, _ratio, measurable = ccg.compute_ratio(db, hours=24)
    assert measurable is False
