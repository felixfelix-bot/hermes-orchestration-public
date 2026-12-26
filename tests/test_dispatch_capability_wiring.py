#!/usr/bin/env python3
"""Guard the WS3 dispatch wiring (static checks for shell/proxy glue)."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_daemon_passes_board_task_priority_and_context():
    text = (ROOT / "state" / "manager" / "scripts"
            / "adaptive-dispatch-daemon.sh").read_text()
    assert "get_next_ready_task()" in text
    assert "board=${board}" in text
    assert "task_id=${task_id}" in text
    assert "priority=${priority}" in text
    assert "projected_context=${estimated_tokens}" in text


def test_proxy_consumes_cache_and_candidate_set():
    text = (ROOT / "scripts" / "engine" / "zai_proxy.py").read_text()
    assert "_models_for_task" in text
    assert "_load_dispatch_tiers" in text
    assert "_load_dispatch_quality_floor" in text
    assert "quality_floor=_floor" in text
    assert "_lookup_task_class" in text
    assert 'gate["candidate_set"]' in text
    assert 'gate["task_class"]' in text
