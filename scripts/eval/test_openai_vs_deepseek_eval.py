#!/usr/bin/env python3
"""Tests for scripts/eval/openai_vs_deepseek_eval.py (dry-run + aggregation)."""
import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "oaidseval", HERE / "openai_vs_deepseek_eval.py")
ev = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ev)


def test_dry_run_makes_no_calls(capsys):
    rc = ev.main(["--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "dry-run plan" in out
    assert "gpt-6-astra" in out
    assert str(len(ev.CANDIDATES) * len(ev.PROBES)) in out


def test_candidates_include_both_families():
    assert any(m.startswith("gpt-") for m in ev.CANDIDATES)
    assert any("deepseek" in m for m in ev.CANDIDATES)
