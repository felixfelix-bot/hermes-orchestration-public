#!/usr/bin/env python3
"""Tests for scripts/engine/bench_ingest.py (external benchmark ingest)."""
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("bench_ingest", HERE / "bench_ingest.py")
bi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bi)

PAYLOAD = {
    "data": [
        {"id": "openai/gpt-5.5", "name": "GPT-5.5",
         "pricing": {"input": 5.28, "output": 31.65},
         "evaluations": {"intelligence": 92, "coding": 93}, "median_tps": 70.0},
        {"id": "deepseek/deepseek-v4.1-flash", "name": "DeepSeek V4.1 Flash",
         "pricing": {"input": 0.09, "output": 0.19},
         "evaluations": {"intelligence": 82, "coding": 85}, "median_tps": 120.0},
    ]
}


def test_parse_maps_known_fields():
    rows = bi.parse_artificial_analysis(PAYLOAD)
    assert len(rows) == 2
    by = {r["id"]: r for r in rows}
    assert by["openai/gpt-5.5"]["input_per_m"] == 5.28
    assert by["openai/gpt-5.5"]["coding"] == 93
    assert by["deepseek/deepseek-v4.1-flash"]["output_per_m"] == 0.19


def test_parse_tolerates_unknown_shape():
    assert bi.parse_artificial_analysis({"unexpected": True}) == []
    rows = bi.parse_artificial_analysis({"data": [{"name": "x"}, 5, {"id": "ok"}]})
    assert [r["id"] for r in rows] == ["x", "ok"]


def test_offline_writes_nothing(tmp_path, capsys):
    out = tmp_path / "p.yaml"
    rc = bi.main(["--offline", "--out", str(out)])
    assert rc == 0 and not out.exists()


def test_from_json_writes_proposal(tmp_path):
    src = tmp_path / "payload.json"
    src.write_text(json.dumps(PAYLOAD))
    out = tmp_path / "proposed.yaml"
    rc = bi.main(["--from-json", str(src), "--out", str(out)])
    assert rc == 0 and out.exists()
    text = out.read_text()
    assert "NOT ROUTED" in text
    assert "openai/gpt-5.5" in text
    assert "artificial_analysis" in text
