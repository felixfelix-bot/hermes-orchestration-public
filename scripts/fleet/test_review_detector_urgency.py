#!/usr/bin/env python3
"""plebeian-review-detector stamps urgency on the review cards it creates.

Measured 2026-10-16: `hermes kanban create` has no urgency field and does not
route through urgency_gate.py, so review cards were created with `urgency NULL`
-> the dispatcher parked them (`urgency-unclassified`, fail-closed) and the
balloon reviews never ran. The detector now classifies each created card `soon`
via urgency_gate.py `set`. Best-effort: a failure must not raise.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DETECTOR = REPO / "state" / "manager" / "scripts" / "plebeian-review-detector.py"


def _load():
    spec = importlib.util.spec_from_file_location("prd", DETECTOR)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_stamp_urgency_invokes_gate_with_card_and_level(monkeypatch, tmp_path):
    m = _load()
    fake_gate = tmp_path / "urgency_gate.py"
    fake_gate.write_text("# fake\n")
    monkeypatch.setattr(m, "_urgency_gate_path", lambda: fake_gate)
    calls = []

    class _R:
        returncode = 0

    def _fake_run(cmd, **kw):
        calls.append(cmd)
        return _R()

    monkeypatch.setattr(m.subprocess, "run", _fake_run)
    m._stamp_urgency("t_abc123", "soon")
    assert calls, "expected a gate invocation"
    cmd = calls[0]
    assert str(fake_gate) in cmd, cmd
    # gate signature: `set <board> <id> <level>`
    assert cmd[2:6] == ["set", m.BOARD, "t_abc123", "soon"], cmd


def test_stamp_urgency_noops_on_bad_id(monkeypatch, tmp_path):
    m = _load()
    fake_gate = tmp_path / "urgency_gate.py"
    fake_gate.write_text("# fake\n")
    monkeypatch.setattr(m, "_urgency_gate_path", lambda: fake_gate)
    calls = []
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: calls.append(a) or None)
    m._stamp_urgency("", "soon")
    m._stamp_urgency("not-a-card", "soon")
    m._stamp_urgency(None, "soon")
    assert calls == [], calls


def test_stamp_urgency_noops_when_gate_missing(monkeypatch):
    m = _load()
    monkeypatch.setattr(m, "_urgency_gate_path", lambda: None)
    calls = []
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: calls.append(a) or None)
    m._stamp_urgency("t_abc123", "soon")
    assert calls == []


def test_stamp_urgency_never_raises(monkeypatch, tmp_path):
    m = _load()
    fake_gate = tmp_path / "urgency_gate.py"
    fake_gate.write_text("# fake\n")
    monkeypatch.setattr(m, "_urgency_gate_path", lambda: fake_gate)

    def _boom(*a, **k):
        raise RuntimeError("gate missing")

    monkeypatch.setattr(m.subprocess, "run", _boom)
    # must not raise
    m._stamp_urgency("t_abc123", "soon")


def test_stamp_urgency_resolver_raise_is_swallowed(monkeypatch):
    m = _load()

    def _boom():
        raise RuntimeError("shallow layout")

    monkeypatch.setattr(m, "_urgency_gate_path", _boom)
    m._stamp_urgency("t_abc123", "soon")  # must not raise


def test_stamp_nonzero_exit_is_diagnosed_not_raised(monkeypatch, tmp_path, capsys):
    m = _load()
    fake_gate = tmp_path / "urgency_gate.py"
    fake_gate.write_text("# fake\n")
    monkeypatch.setattr(m, "_urgency_gate_path", lambda: fake_gate)

    class _R:
        returncode = 2
        stderr = "boom"

    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: _R())
    m._stamp_urgency("t_abc123", "soon")  # must not raise
    err = capsys.readouterr().err
    assert "urgency stamp failed" in err and "t_abc123" in err, err


def test_urgency_gate_path_resolves_repo_layout():
    """The real resolver (not monkeypatched) finds the repo copy."""
    m = _load()
    g = m._urgency_gate_path()
    assert g is not None and g.name == "urgency_gate.py", g
    assert g.exists()


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
