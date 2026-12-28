#!/usr/bin/env python3
"""Real output-latency telemetry for the market router."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


@pytest.fixture(scope="module")
def zp():
    saved = sys.modules.get("zai_proxy")
    for p in (str(HERE), str(HERE / "src")):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location("zai_proxy", HERE / "zai_proxy.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["zai_proxy"] = mod
    spec.loader.exec_module(mod)
    yield mod
    if saved is None:
        sys.modules.pop("zai_proxy", None)
    else:
        sys.modules["zai_proxy"] = saved


def test_observed_output_rate_is_generation_rate_not_tokens_per_request(zp):
    # One output token is effectively the first token; 99 remaining over 10s.
    assert zp._observed_output_tokens_per_second(100, 1000, 11000) == pytest.approx(9.9)
    assert zp._observed_output_tokens_per_second(1, 1000, 2000) is None
    assert zp._observed_output_tokens_per_second(100, None, 11000) is None
    # Buffered SSE: all output arrived in one chunk at the end -> no fake rate.
    assert zp._observed_output_tokens_per_second(32, 24878, 24880) is None


def test_api_calls_schema_and_insert_store_latency(zp, monkeypatch, tmp_path):
    db = tmp_path / "usage.db"
    monkeypatch.setattr(zp, "USAGE_DB", db)
    monkeypatch.setattr(zp, "_usage_db_conn", None)
    zp._log_api_call(
        key_name="numes", model="kimi-k3.1-pro", prompt_tokens=10,
        completion_tokens=100, total_tokens=110, status_code=200,
        duration_ms=11000, first_token_ms=1000,
        output_tokens_per_second=9.9,
    )
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(api_calls)")}
    assert {"first_token_ms", "output_tokens_per_second"} <= cols
    row = conn.execute(
        "SELECT first_token_ms, output_tokens_per_second FROM api_calls").fetchone()
    conn.close()
    assert row == (1000, pytest.approx(9.9))


def test_numes_route_accounting_uses_charged_msats(monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    here = Path(__file__).resolve().parent
    saved = sys.modules.get("zai_proxy")
    for p in (str(here), str(here / "src")):
        if p not in sys.path:
            sys.path.insert(0, p)
    spec = importlib.util.spec_from_file_location("zai_proxy", here / "zai_proxy.py")
    zp = importlib.util.module_from_spec(spec)
    sys.modules["zai_proxy"] = zp
    spec.loader.exec_module(zp)
    try:
        monkeypatch.setenv("BTC_USD_RATE", "80000")
        sse = (b'data: {"usage":{"total_tokens":100,"cost":{"charged_msats":0,'
               b'"total_msats":0}}}\n\n')
        assert zp._extract_cost("numes", sse, 100) == (0.0, "measured")
        sse2 = (b'data: {"usage":{"total_tokens":100,"cost":{"charged_msats":1250,'
                b'"total_msats":1250}}}\n\n')
        assert zp._extract_cost("numes", sse2, 100) == (
            pytest.approx(0.001), "measured")
    finally:
        if saved is None:
            sys.modules.pop("zai_proxy", None)
        else:
            sys.modules["zai_proxy"] = saved


def test_all_completed_calls_get_observation_rate(zp, monkeypatch, tmp_path):
    db = tmp_path / "usage2.db"
    monkeypatch.setattr(zp, "USAGE_DB", db)
    monkeypatch.setattr(zp, "_usage_db_conn", None)
    zp._log_api_call(
        key_name="deepseek", model="deepseek-flash", completion_tokens=100,
        total_tokens=120, status_code=200, duration_ms=10000,
    )
    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT first_token_ms, output_tokens_per_second FROM api_calls").fetchone()
    conn.close()
    assert row[0] is None  # non-streamed: never mislabel whole-request latency
    assert row[1] == pytest.approx(10.0)
