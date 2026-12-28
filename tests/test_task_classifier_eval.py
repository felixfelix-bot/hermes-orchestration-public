#!/usr/bin/env python3
"""Tests for the offline classifier evaluation harness (WS5B)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "task_classifier_eval", ROOT / "scripts" / "fleet" / "task_classifier_eval.py")
ev = importlib.util.module_from_spec(SPEC)
sys.modules["task_classifier_eval"] = ev
SPEC.loader.exec_module(ev)

ROWS = [{"title": "a", "task_class": "coding"},
        {"title": "b", "task_class": "docs"}]


def _pred(row):
    if row["title"] == "a":
        return {"task_class": "coding", "confidence": 0.9}
    return {"task_class": "docs", "confidence": 0.4}


def test_accuracy_confusion_and_calibration():
    rep = ev.evaluate(ROWS, _pred)
    assert rep["n"] == 2 and rep["predicted"] == 2
    assert rep["accuracy"] == 1.0
    assert rep["confusion"]["coding"]["coding"] == 1
    assert rep["mean_confidence_error"] == 0.35
    assert rep["brier"] == 0.185


def test_min_confidence_abstains():
    rep = ev.evaluate(ROWS, _pred, min_confidence=0.5)
    assert rep["predicted"] == 1 and rep["abstain"] == 1
    assert rep["coverage"] == 0.5
    assert rep["accuracy"] == 1.0


def test_predictor_exception_is_abstain():
    def boom(_row):
        raise RuntimeError("classifier down")
    rep = ev.evaluate(ROWS, boom)
    assert rep["predicted"] == 0 and rep["abstain"] == 2
    assert rep["errors"] == 2


def test_baseline_predictor():
    assert ev.deterministic_predictor({"title": "Fix bug in router"})["task_class"] == "coding"
    assert ev.deterministic_predictor({"title": "Update README docs"})["task_class"] == "docs"


def test_load_jsonl_skips_invalid(tmp_path):
    p = tmp_path / "labels.jsonl"
    p.write_text('{"title":"x","task_class":"coding"}\nnot-json\n\n'
                 '{"title":"y"}\n{"title":"z","task_class":"docs"}\n')
    rows = ev.load_jsonl(p)
    assert [r["task_class"] for r in rows] == ["coding", "docs"]
