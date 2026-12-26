#!/usr/bin/env python3
"""Unit tests for the freeze guard's stale-TTL + freeze-loop auto-clear.

Pure-function / tmp-tree tests — no network, no live sentinels. Run:
  python3 -m pytest scripts/fleet/test_fleet_freeze_guard.py -q
or standalone:
  python3 scripts/fleet/test_fleet_freeze_guard.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sandbox(tmp: Path):
    fz = _load("fleet_freeze_guard")
    bot = tmp / "bot"
    bot.mkdir(parents=True)
    fz.HERMES = tmp
    fz.BOT = bot
    fz.LEDGER = bot / "fleet_interventions.jsonl"
    fz.USAGE_DB = bot / "zai_usage.db"
    fz.FROZEN = bot / ".dispatch_frozen"
    fz.OFFLOAD_DISABLED = bot / ".fleet_offload_disabled"
    fz.QUARANTINE = bot / ".fleet_quarantine"
    fz.ESTOP = tmp / "ESTOP"
    fz.POLICY = bot / "freeze_policy.json"
    fz.STATE = tmp / "state" / "freeze_guard.json"
    return fz


def _freeze(fz, *, expires_at=None, reason="test"):
    fz.ESTOP.write_text(json.dumps({"engaged_at": "x", "reason": reason,
                                    "expires_at": expires_at}))
    fz.FROZEN.touch()
    fz.OFFLOAD_DISABLED.touch()


def test_no_marker_is_silent(tmp_path):
    fz = _sandbox(tmp_path)
    assert fz.run(6, 86400, True, now=time.time(), ttl=1800) == []


def test_fresh_marker_not_cleared(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    _freeze(fz, expires_at=now + 1800)
    assert fz.run(6, 86400, True, now=now, ttl=1800) == []
    assert fz.FROZEN.exists()


def test_expired_marker_cleared(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    _freeze(fz, expires_at=now - 5)
    msgs = fz.run(6, 86400, True, now=now, ttl=1800)
    assert any("STALE-FREEZE auto-cleared" in m for m in msgs)
    assert not fz.FROZEN.exists()
    assert not fz.OFFLOAD_DISABLED.exists()
    assert not fz.ESTOP.exists()


def test_legacy_marker_aged_out(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    _freeze(fz, expires_at=None)
    old = now - 3600
    os.utime(fz.ESTOP, (old, old))
    msgs = fz.run(6, 86400, True, now=now, ttl=1800)
    assert any("age" in m and "ttl" in m for m in msgs)
    assert not fz.FROZEN.exists()


def test_ttl_zero_is_sticky(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    _freeze(fz, expires_at=now - 5)
    assert fz.run(6, 86400, True, now=now, ttl=0) == []
    assert fz.FROZEN.exists()


def test_quarantine_not_auto_lifted(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    _freeze(fz, expires_at=now - 5)
    fz.QUARANTINE.touch()
    msgs = fz.run(6, 86400, True, now=now, ttl=1800)
    assert any("quarantine marker present" in m for m in msgs)
    assert fz.FROZEN.exists()


def test_freeze_loop_cleared(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    _freeze(fz, expires_at=now + 99999)  # fresh, so not stale
    with fz.LEDGER.open("w") as fh:
        for i in range(6):
            fh.write(json.dumps({"ts": now - i, "action": "freeze"}) + "\n")
    msgs = fz.run(6, 86400, True, now=now, ttl=1800)
    assert any("FREEZE-LOOP auto-cleared" in m for m in msgs)
    assert not fz.FROZEN.exists()


def test_no_clear_flag_keeps_marker(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    _freeze(fz, expires_at=now - 5)
    fz.run(6, 86400, False, now=now, ttl=1800)
    assert fz.FROZEN.exists()


def test_estop_only_stale_is_cleared(tmp_path):
    """2026-09-21 incident: a stray sim wrote ONLY ~/.hermes/ESTOP (no
    .dispatch_frozen). The guard gated on FROZEN, saw "no marker", and left the
    expired freeze holding every spawn for hours. It must clear ESTOP alone."""
    fz = _sandbox(tmp_path)
    now = time.time()
    fz.ESTOP.write_text(json.dumps({"engaged_at": "t", "reason": "sim",
                                    "expires_at": now - 5}))
    assert not fz.FROZEN.exists()
    msgs = fz.run(6, 86400, True, now=now, ttl=1800)
    assert any("STALE-FREEZE auto-cleared" in m for m in msgs)
    assert not fz.ESTOP.exists()


def test_estop_only_fresh_not_cleared(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    fz.ESTOP.write_text(json.dumps({"engaged_at": "t", "reason": "real",
                                    "expires_at": now + 600}))
    assert fz.run(6, 86400, True, now=now, ttl=1800) == []
    assert fz.ESTOP.exists()


def test_estop_only_legacy_aged_out(tmp_path):
    fz = _sandbox(tmp_path)
    now = time.time()
    fz.ESTOP.write_text(json.dumps({"engaged_at": "t", "reason": "legacy"}))
    old = now - 3600
    os.utime(fz.ESTOP, (old, old))
    msgs = fz.run(6, 86400, True, now=now, ttl=1800)
    assert any("STALE-FREEZE auto-cleared" in m for m in msgs)
    assert not fz.ESTOP.exists()


if __name__ == "__main__":
    import sys
    import traceback
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(Path(__import__("tempfile").mkdtemp()))
                print(f"ok   {name}")
            except Exception:  # noqa: BLE001
                fails += 1
                print(f"FAIL {name}")
                traceback.print_exc()
    sys.exit(1 if fails else 0)
