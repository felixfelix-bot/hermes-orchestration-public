#!/usr/bin/env python3
"""Unit tests for fleet_freeze_guard (§15.2). Run:
  python3 -m pytest tests/test_fleet_freeze_guard.py -q
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, HERE.parent / "scripts" / "fleet" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fg = _load("fleet_freeze_guard")


def _ledger(tmp, actions, now=1_000_000.0):
    p = tmp / "fleet_interventions.jsonl"
    lines = []
    for i, a in enumerate(actions):
        lines.append(json.dumps({"ts": now - i, "action": a}))
    p.write_text("\n".join(lines) + "\n")
    return p


def test_count_and_threshold(tmp_path):
    led = _ledger(tmp_path, ["freeze"] * 7 + ["throttle"] * 3)
    assert fg.count_actions(led, 86400, 1_000_000.0) == 7
    assert fg.should_clear(7, 6, marker_present=True)
    assert not fg.should_clear(7, 6, marker_present=False)
    assert not fg.should_clear(3, 6, marker_present=True)


def test_count_ignores_old(tmp_path):
    led = _ledger(tmp_path, ["freeze", "freeze"])  # ts now, now-1
    assert fg.count_actions(led, 0, 1_000_000.0) == 1  # window 0: only ts==now


def test_run_autoclears_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(fg, "LEDGER", _ledger(tmp_path, ["freeze"] * 8))
    frozen = tmp_path / ".dispatch_frozen"
    frozen.write_text("x")
    monkeypatch.setattr(fg, "FROZEN", frozen)
    monkeypatch.setattr(fg, "ESTOP", tmp_path / "ESTOP")   # never touch the real sentinel
    monkeypatch.setattr(fg, "OFFLOAD_DISABLED", tmp_path / ".fleet_offload_disabled")
    monkeypatch.setattr(fg, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(fg, "_alert", lambda d: None)
    msgs = fg.run(threshold=6, window=86400, clear=True, now=1_000_000.0)
    assert not frozen.exists()
    assert any("auto-cleared" in m for m in msgs)


def test_run_silent_when_below_threshold(tmp_path, monkeypatch):
    monkeypatch.setattr(fg, "LEDGER", _ledger(tmp_path, ["freeze"]))
    frozen = tmp_path / ".dispatch_frozen"
    frozen.write_text("x")
    monkeypatch.setattr(fg, "FROZEN", frozen)
    monkeypatch.setattr(fg, "ESTOP", tmp_path / "ESTOP")   # never touch the real sentinel
    monkeypatch.setattr(fg, "OFFLOAD_DISABLED", tmp_path / ".x")
    monkeypatch.setattr(fg, "STATE", tmp_path / "state.json")
    assert fg.run(threshold=6, window=86400, clear=True, now=1_000_000.0) == []
    assert frozen.exists()


class _MP:
    """Minimal pytest.monkeypatch shim for the standalone runner."""

    def __init__(self):
        self._undo = []

    def setattr(self, obj, name, val):
        self._undo.append((obj, name, getattr(obj, name)))
        setattr(obj, name, val)

    def undo(self):
        for obj, name, val in reversed(self._undo):
            setattr(obj, name, val)


if __name__ == "__main__":
    import sys
    import tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            args = fn.__code__.co_varnames[:fn.__code__.co_argcount]
            try:
                if "tmp_path" in args:
                    with tempfile.TemporaryDirectory() as d:
                        mp = _MP()
                        if "monkeypatch" in args:
                            fn(Path(d), mp)
                        else:
                            fn(Path(d))
                        mp.undo()
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
