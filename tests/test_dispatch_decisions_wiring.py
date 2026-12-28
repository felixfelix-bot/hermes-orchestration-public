#!/usr/bin/env python3
"""Guard the WS3 audit-log wiring in the dispatch gate endpoint."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_dispatch_gate_logs_decision_fields():
    text = (ROOT / "scripts" / "engine" / "zai_proxy.py").read_text()
    assert "_log_dispatch_decision" in text
    assert "board=board" in text and "task_id=task_id" in text
    assert "candidate_set=info.get(\"candidate_set\")" in text
    assert "classification_source=info.get(\"classification_source\")" in text
