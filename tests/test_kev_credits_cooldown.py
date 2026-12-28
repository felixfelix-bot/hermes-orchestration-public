"""Kev Decisions credit-exhaustion cooldown (2026-10-27)."""
from __future__ import annotations

import sys
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import kev_decisions as kd  # noqa: E402


def test_402_sets_cooldown_and_short_circuits(monkeypatch, tmp_path):
    marker = tmp_path / ".kev_credits_cooldown"
    monkeypatch.setattr(kd, "CREDITS_COOLDOWN", marker)
    monkeypatch.setattr(kd, "api_key", lambda: "test-key")
    monkeypatch.setattr(kd, "remote_allowed", lambda: True)
    calls = []

    def boom(*args, **kwargs):
        calls.append(1)
        raise urllib.error.HTTPError("url", 402, "pay", {}, None)

    monkeypatch.setattr(kd.urllib.request, "urlopen", boom)
    state = {"x": 1}
    questions = {"best_model": {"type": "choice", "options": ["a"]}}

    assert kd.decide(state, questions, retries=0) is None
    assert marker.exists()

    # Second call must not touch the endpoint while the cooldown is live.
    assert kd.decide(state, questions, retries=0) is None
    assert len(calls) == 1
