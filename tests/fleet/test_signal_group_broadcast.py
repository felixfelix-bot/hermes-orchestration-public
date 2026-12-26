"""Tests for signal_group_broadcast (2026-10-13)."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

SPEC = (pathlib.Path(__file__).resolve().parents[2]
        / "scripts/fleet/signal_group_broadcast.py")
_s = importlib.util.spec_from_file_location("sgb", SPEC)
sgb = importlib.util.module_from_spec(_s)
sys.modules["sgb"] = sgb
_s.loader.exec_module(sgb)


class _Resp:
    def __init__(self, payload): self._p = payload
    def read(self): return json.dumps(self._p).encode()
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_list_member_groups_filters_and_dedups(monkeypatch):
    payload = {"result": [
        {"id": "a", "name": "infra-ops", "isMember": True},
        {"id": "b", "name": "RNA", "isMember": True},
        {"id": "b", "name": "RNA-dup", "isMember": True},      # dup id
        {"id": "c", "name": "not-member", "isMember": False},  # filtered
        {"id": "", "isMember": True},                          # empty id
    ]}
    monkeypatch.setattr(sgb.urllib.request, "urlopen", lambda *a, **k: _Resp(payload))
    groups = sgb.list_member_groups("+1")
    assert [g["id"] for g in groups] == ["a", "b"]
    assert groups[1]["name"] == "RNA"


def test_send_signal_uses_group_prefix(monkeypatch):
    captured = {}

    class _P:
        returncode = 0
        stderr = b""

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["kw"] = kw
        return _P()

    monkeypatch.setattr(sgb.subprocess, "run", fake_run)
    assert sgb.send_signal("ABC=", "hi")
    assert captured["cmd"] == ["hermes", "send", "-t", "signal:group:ABC=",
                               "-f", "-", "-q"]
    assert captured["kw"]["input"] == b"hi"


def test_marker_idempotency(tmp_path):
    m = tmp_path / "marker"
    assert sgb.load_marker(m) == set()
    sgb.save_marker(m, {"a", "b"})
    assert sgb.load_marker(m) == {"a", "b"}
    sgb.save_marker(m, {"a", "b", "c"})
    assert sgb.load_marker(m) == {"a", "b", "c"}
