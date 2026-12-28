#!/usr/bin/env python3
"""Phase 2 Kalman extension audit: noise/drift metrics and gate recommendation."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import kalman_state_audit as ksa  # noqa: E402


def _db(path: Path, rows: list[tuple], with_kalman: bool = True) -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE api_calls (ts REAL, model TEXT, key_name TEXT, "
                "status_code INTEGER, duration_ms INTEGER, completion_tokens INTEGER, "
                "total_tokens INTEGER, cost_usd REAL)")
    con.executemany("INSERT INTO api_calls VALUES (?,?,?,?,?,?,?,?)", rows)
    if with_kalman:
        con.execute("CREATE TABLE kalman_samples (ts REAL, uncertainty REAL)")
        con.execute("INSERT INTO kalman_samples VALUES (?, ?)", (1000.0, 0.2))
    con.commit()
    con.close()
    return path


def _rows(n=60, *, cost_base=0.001, cost_span=0.0, latency_base=1000,
          latency_span=0, status=200, comp=100):
    out = []
    for i in range(n):
        cost = cost_base + (cost_span if i % 2 else 0.0)
        latency = latency_base + (latency_span if i % 2 else 0.0)
        out.append((1000.0 + i, "deepseek/deepseek-v4.1-flash-1214",
                    "deepseek", status, latency, comp, 1000, cost))
    return out


def test_stable_live_inputs_do_not_warrant_kalman_extension(tmp_path):
    db = _db(tmp_path / "usage.db", _rows())
    empty_hist = tmp_path / "kev_history.json"
    empty_hist.write_text(json.dumps({"history": {}}))
    rep = ksa.audit(db, window_days=7, now=2000.0,
                    kev_history=empty_hist)
    assert rep["ok"] is True
    assert rep["rows"] == 60
    assert rep["needs_kalman_extension"] is False
    assert rep["recommendation"] == "not-warranted-deterministic-scorer-suffices"
    assert rep["quality_drift"]["available"] is False
    assert rep["quality_drift"]["reason"] == "kev_history_empty"
    g = rep["groups"][0]
    assert g["cost_per_m"]["cv"] == 0.0
    assert g["latency_per_1k_output"]["iqr_ratio"] == 0.0
    assert g["error_rate"] == 0.0
    assert rep["kalman_samples"]["samples"] == 1


def test_material_cost_or_latency_noise_recommends_extension(tmp_path):
    db = _db(tmp_path / "noisy.db",
             _rows(cost_base=0.001, cost_span=0.002,
                   latency_base=1000, latency_span=3000))
    rep = ksa.audit(db, window_days=7, now=2000.0)
    assert rep["ok"] is True
    assert rep["needs_kalman_extension"] is True
    assert any("cost_cv" in r for r in rep["reasons"])
    assert any("latency_iqr_ratio" in r for r in rep["reasons"])
    assert rep["recommendation"] == "extend-kalman-smoothing"


def test_error_and_empty_rates_and_quality_history_detection(tmp_path):
    rows = _rows(n=60, status=500)
    db = _db(tmp_path / "errors.db", rows)
    rep = ksa.audit(db, window_days=7, now=2000.0)
    assert rep["needs_kalman_extension"] is True
    assert any("error_rate" in r for r in rep["reasons"])
    hist = tmp_path / "hist.json"
    hist.write_text(json.dumps({"history": {
        "coding/deepseek": {"axes": {"math": 0.7}, "quality_delta": 0.1}}}))
    rep2 = ksa.audit(db, window_days=7, now=2000.0, kev_history=hist)
    assert rep2["quality_drift"]["available"] is True
    assert rep2["quality_drift"]["entries"] == 1


def test_missing_db_is_structured_failure(tmp_path):
    rep = ksa.audit(tmp_path / "missing.db")
    assert rep["ok"] is False
    assert rep["error"] == "usage_db_missing"


def test_cli_json_output(tmp_path, capsys):
    import time
    rows = [(time.time() - 100 + i, *r[1:]) for i, r in enumerate(_rows(n=5))]
    db = _db(tmp_path / "usage.db", rows)
    rc = ksa.main(["--db", str(db), "--window-days", "7",
                   "--min-samples", "50", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["rows"] == 5
