#!/usr/bin/env python3
"""Route/cost visibility helpers: headers + last-route query/format."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "route_visibility_test", ROOT / "scripts" / "engine" / "src" / "route_visibility.py")
rv = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rv
SPEC.loader.exec_module(rv)


def test_route_headers_include_requested_served_lane_tier_cost():
    out = dict(rv.route_headers("tier/fleet-3", "deepseek/deepseek-v4.1-flash-1214",
                                "ollama_cloud", "tier/fleet-3", 0.05))
    assert out["X-Hermes-Requested-Model"] == "tier/fleet-3"
    assert out["X-Hermes-Served-Model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert out["X-Hermes-Served-Lane"] == "ollama_cloud"
    assert out["X-Hermes-Tier"] == "tier/fleet-3"
    assert out["X-Hermes-Effective-Cost-Per-M"] == "0.050000"


def test_route_headers_skip_infinite_cost():
    out = dict(rv.route_headers("tier/fleet-3", "m", "lane", "tier/fleet-3", float("inf")))
    assert "X-Hermes-Effective-Cost-Per-M" not in out


def test_latest_route_reads_api_calls_and_tier_resolution(tmp_path):
    db = tmp_path / "zai_usage.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE api_calls (ts REAL, model TEXT, key_name TEXT, "
                "cost_usd REAL, cost_source TEXT, prompt_tokens INTEGER, "
                "completion_tokens INTEGER, total_tokens INTEGER, duration_ms INTEGER, "
                "session_id TEXT, status_code INTEGER, tier TEXT)")
    con.execute("CREATE TABLE tier_resolutions (ts REAL, mode TEXT, tier TEXT, "
                "resolved_model TEXT, reason TEXT, session_id TEXT, incumbent TEXT, "
                "switched INTEGER, would_cost REAL, actual_model TEXT, candidates TEXT)")
    con.execute("INSERT INTO api_calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (100.0, "deepseek/deepseek-v4.1-flash-1214", "ollama_cloud",
                 0.00042, "measured", 1000, 100, 1100, 500, "sess1", 200, "flat_router"))
    con.execute("INSERT INTO tier_resolutions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (99.0, "live", "tier/fleet-3", "deepseek/deepseek-v4.1-flash-1214",
                 "cheapest_qualified", "sess1", None, 0, 0.05, None, "[]"))
    con.commit(); con.close()
    rec = rv.latest_route(db, session="sess1")
    assert rec["ok"] is True
    assert rec["tier"] == "tier/fleet-3"
    assert rec["resolved_model"] == "deepseek/deepseek-v4.1-flash-1214"
    assert rec["served_lane"] == "ollama_cloud"
    assert rec["cost_usd"] == 0.00042
    txt = rv.format_route(rec)
    assert "tier/fleet-3 -> deepseek/deepseek-v4.1-flash-1214 via ollama_cloud" in txt
    assert "$0.000420" in txt


def test_latest_route_missing_db_is_structured(tmp_path):
    rec = rv.latest_route(tmp_path / "missing.db")
    assert rec["ok"] is False and "error" in rec
    assert "unavailable" in rv.format_route(rec)


def test_zai_proxy_wires_route_headers_and_last_route_endpoint():
    src = (ROOT / "scripts" / "engine" / "zai_proxy.py").read_text()
    assert "_route_headers" in src
    assert "_route_lane_for_headers" in src
    assert 'self.path.startswith("/v1/route/last")' in src
    assert "latest_route" in src


def test_latest_route_surfaces_superseded_snapshot_warning(tmp_path):
    import json
    db = tmp_path / "zai_usage.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE api_calls (ts REAL, model TEXT, key_name TEXT, "
                "cost_usd REAL, cost_source TEXT, prompt_tokens INTEGER, "
                "completion_tokens INTEGER, total_tokens INTEGER, duration_ms INTEGER, "
                "session_id TEXT, status_code INTEGER, tier TEXT)")
    con.execute("CREATE TABLE tier_resolutions (ts REAL, mode TEXT, tier TEXT, "
                "resolved_model TEXT, reason TEXT, session_id TEXT, incumbent TEXT, "
                "switched INTEGER, would_cost REAL, actual_model TEXT, candidates TEXT)")
    cands = json.dumps([
        {"model": "deepseek/deepseek-v4.1-flash-1017", "chosen": "cheapest_qualified",
         "superseded_warning": [{"chosen": "deepseek/deepseek-v4.1-flash-1017",
                                 "successor": "deepseek/deepseek-v4.1-flash-1214"}]},
    ])
    con.execute("INSERT INTO api_calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (100.0, "deepseek/deepseek-v4.1-flash-1017", "openrouter",
                 0.00042, "measured", 1000, 100, 1100, 500, "sess1", 200, "flat_router"))
    con.execute("INSERT INTO tier_resolutions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (99.0, "live", "tier/fleet-3", "deepseek/deepseek-v4.1-flash-1017",
                 "cheapest_qualified", "sess1", None, 0, 0.05, None, cands))
    con.commit(); con.close()
    rec = rv.latest_route(db, session="sess1")
    assert rec["superseded_warning"]
    assert rec["superseded_warning"][0]["successor"].endswith("1214")
    assert "WARN superseded-snapshot-selected" in rv.format_route(rec)
    # No warning key when the chosen model is clean.
    ok = dict(rec, superseded_warning=None)
    assert "WARN" not in rv.format_route(ok)
