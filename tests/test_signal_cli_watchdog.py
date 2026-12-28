#!/usr/bin/env python3
"""Tests for signal_cli_watchdog.py gateway-leak policy (D-135)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
spec = importlib.util.spec_from_file_location(
    "scw", HERE / "signal_cli_watchdog.py")
scw = importlib.util.module_from_spec(spec); spec.loader.exec_module(scw)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    restarts = []
    notes = []
    scw._gateway_pid = lambda: 4242
    scw._restart_gateway = lambda: restarts.append(1)
    scw._notify = lambda m: notes.append(m)
    scw.STRIKES_REQUIRED = 2
    scw.CLOSE_WAIT_MAX = 40

    state = {}
    scw._close_wait_count = lambda pid: 5
    scw._gateway_idle = lambda: True
    scw._check_gateway_leak(state)
    check("below_threshold_no_restart", not restarts)
    check("below_threshold_strikes0", state.get("cw_strikes", 0) == 0)

    scw._close_wait_count = lambda pid: 71
    scw._gateway_idle = lambda: False
    scw._check_gateway_leak(state)
    check("busy_no_restart", not restarts)
    check("busy_strikes0", state.get("cw_strikes", 0) == 0)

    scw._gateway_idle = lambda: True
    scw._check_gateway_leak(state)
    check("first_strike_no_restart", not restarts)
    check("first_strike_counted", state["cw_strikes"] == 1)

    scw._check_gateway_leak(state)
    check("second_strike_restarts", len(restarts) == 1)
    check("strikes_reset", state["cw_strikes"] == 0)
    check("issue_recorded", state.get("last_issue") == "close_wait_leak")
    check("alerted", any("leak" in n for n in notes))

    # A busy blip resets the count so we never restart mid-turn.
    scw._close_wait_count = lambda pid: 71
    scw._gateway_idle = lambda: True
    scw._check_gateway_leak(state)
    scw._gateway_idle = lambda: False
    scw._check_gateway_leak(state)
    scw._gateway_idle = lambda: True
    scw._check_gateway_leak(state)
    check("busy_resets", state["cw_strikes"] == 1)
    check("no_double_restart", len(restarts) == 1)
    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()


def test_duplicate_instance_detection_sets_flag(monkeypatch):
    state = {}
    monkeypatch.setattr(scw, "_read_signal_journal",
                        lambda mins: ["Connection closed unexpectedly"] * 20)
    monkeypatch.setattr(scw, "_notify", lambda msg: None)
    scw._check_duplicate_instance(state)
    assert state["duplicate_instance"] is True
    assert state["last_issue"] == "duplicate_instance_ws_fight"


def test_duplicate_skips_decrypt_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(scw, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(scw, "_is_signal_cli_running", lambda: True)
    monkeypatch.setattr(scw, "_is_port_open", lambda port: True)
    monkeypatch.setattr(scw, "_who_has_port", lambda port: None)
    monkeypatch.setattr(scw, "_check_gateway_leak", lambda s: None)
    monkeypatch.setattr(scw, "_check_duplicate_instance",
                        lambda s: s.update(duplicate_instance=True))
    called = []
    monkeypatch.setattr(scw, "_check_decrypt_health",
                        lambda s: called.append("decrypt"))
    assert scw.check_and_fix() is True
    assert called == []
