#!/usr/bin/env python3
"""Tests for the fleet heartbeat-visibility invariant.

Run: python3 -m pytest tests/test_fleet_visibility_check.py -q
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "fleet" / "fleet_visibility_check.py"

spec = importlib.util.spec_from_file_location("fleet_visibility_check", SCRIPT)
fvc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fvc)

NOW = 1_000_000.0
CFG = {"node": "node-a", "peers": [{"name": "node-b"}, {"name": "node-f"}]}


def _hb(node, age=1.0):
    return {"node": node, "ts": NOW - age}


def test_healthy_fleet_has_no_problems():
    fresh, problems = fvc.evaluate(
        CFG, _hb("node-a"), {"node-b": _hb("node-b"), "node-f": _hb("node-f")}, NOW)
    assert problems == []
    assert fresh == 3


def test_stale_peer_is_reported():
    fresh, problems = fvc.evaluate(
        CFG, _hb("node-a"),
        {"node-b": _hb("node-b", age=9999), "node-f": _hb("node-f")}, NOW)
    assert any("node-b" in p and "stale" in p for p in problems)
    assert fresh == 2


def test_missing_peer_file_is_reported():
    fresh, problems = fvc.evaluate(
        CFG, _hb("node-a"), {"node-b": _hb("node-b")}, NOW)
    assert any("node-f" in p and "no heartbeat" in p for p in problems)


def test_blind_fleet_when_fewer_than_min_fresh():
    fresh, problems = fvc.evaluate(
        CFG, _hb("node-a", age=9999),
        {"node-b": _hb("node-b", age=9999), "node-f": _hb("node-f", age=9999)}, NOW)
    assert fresh == 0
    assert any("blind" in p for p in problems)


def test_missing_local_heartbeat_is_reported():
    _, problems = fvc.evaluate(CFG, None, {"node-b": _hb("node-b")}, NOW)
    assert any("self" in p for p in problems)


# --- end-to-end: run the real script as a subprocess -----------------------


def _run(bot_dir: Path, tmp_env_dir: Path, *extra, hermes_home=None):
    env = dict(os.environ)
    env["FLEET_BOT_DIR"] = str(bot_dir)
    if hermes_home is not None:
        env["HERMES_HOME"] = str(hermes_home)
    else:
        env.pop("HERMES_HOME", None)
    r = subprocess.run([sys.executable, str(SCRIPT), *extra],
                       capture_output=True, text=True, env=env, cwd=tmp_env_dir)
    return r.returncode, r.stdout, r.stderr


def _healthy_bot(tmp_path: Path) -> Path:
    """A fixture fleet dir that is healthy RIGHT NOW (fresh heartbeats)."""
    import time
    bot = tmp_path / "bot"
    (bot / "peers").mkdir(parents=True)
    now = time.time()
    (bot / "fleet.json").write_text(json.dumps(CFG))
    (bot / "fleet_heartbeat.json").write_text(json.dumps(_hb("node-a", age=1)))
    (bot / "peers" / "node-b.json").write_text(json.dumps(_hb("node-b", age=1)))
    (bot / "peers" / "node-f.json").write_text(json.dumps(_hb("node-f", age=1)))
    # re-stamp with real wall-clock freshness
    for f in [bot / "fleet_heartbeat.json", bot / "peers" / "node-b.json",
              bot / "peers" / "node-f.json"]:
        d = json.loads(f.read_text())
        d["ts"] = time.time() - 1
        f.write_text(json.dumps(d))
    return bot


def test_regression_hermes_home_decoy_is_ignored(tmp_path):
    """Today's incident (2026-10-09): the cron scheduler sets HERMES_HOME to
    the profile dir whose bot/ has no fleet data. FLEET_BOT_DIR must win."""
    bot = _healthy_bot(tmp_path)
    decoy = tmp_path / "profile-home"
    (decoy / "bot").mkdir(parents=True)  # exists but EMPTY of fleet data
    code, out, err = _run(bot, tmp_path, hermes_home=decoy)
    assert code == 0, (out, err)
    assert out == ""


def test_misconfigured_dir_is_exit_2_with_path(tmp_path):
    empty = tmp_path / "nowhere-bot"
    empty.mkdir()
    code, out, err = _run(empty, tmp_path)
    assert code == 2, (out, err)
    assert "monitor misconfigured" in out
    assert str(empty) in out  # the path IS the diagnosis
    assert "FLEET-VISIBILITY" in out


def _broken_bot(tmp_path: Path) -> Path:
    """fleet.json exists (so not a misconfig) but nothing else does."""
    bot = tmp_path / "broken-bot"
    bot.mkdir(parents=True)
    (bot / "fleet.json").write_text(json.dumps(CFG))
    return bot


def test_suppression_same_problem_twice_inside_window(tmp_path):
    bot = _broken_bot(tmp_path)
    c1, out1, _ = _run(bot, tmp_path)
    assert c1 == 1
    assert "no heartbeat published" in out1
    c2, out2, _ = _run(bot, tmp_path)
    assert c2 == 0
    assert out2 == ""
    assert (bot / "fleet_visibility_state.json").exists()


def test_realert_forced_with_zero_window(tmp_path):
    bot = _broken_bot(tmp_path)
    c1, out1, _ = _run(bot, tmp_path, "--re-alert-s", "0")
    assert c1 == 1 and out1
    c2, out2, _ = _run(bot, tmp_path, "--re-alert-s", "0")
    assert c2 == 1
    assert "no heartbeat published" in out2


def test_changed_problem_set_alerts_immediately(tmp_path):
    import time
    bot = _broken_bot(tmp_path)  # problem: no self hb, no peers
    c1, out1, _ = _run(bot, tmp_path)
    assert c1 == 1
    # change the problem set: give the self heartbeat (fresh) but keep peers missing
    (bot / "fleet_heartbeat.json").write_text(
        json.dumps({"node": "node-a", "ts": time.time() - 1}))
    c2, out2, _ = _run(bot, tmp_path)  # still inside the window
    assert c2 == 1
    assert "no heartbeat file" in out2  # different problem set -> not suppressed


def test_healthy_run_keeps_alert_record(tmp_path):
    """CONTRACT CHANGED 2026-10-09 (flap bug).

    Was: a healthy run deleted the state file. That made an oscillating node
    re-page on every oscillation, because recovery erased the evidence that the
    identical problem had just been reported (raw ledger: silent, silent,
    FAILED, silent, silent, FAILED ~15 min apart).

    Now: a healthy run stays silent but KEEPS the last alert record, so the same
    problem returning inside the re-alert window is suppressed instead of paged.
    """
    import time
    bot = _broken_bot(tmp_path)
    c1, out1, _ = _run(bot, tmp_path)
    assert c1 == 1
    state_path = bot / "fleet_visibility_state.json"
    assert state_path.exists()
    first_sig = json.loads(state_path.read_text())["signature"]
    # heal the fleet
    (bot / "fleet_heartbeat.json").write_text(
        json.dumps({"node": "node-a", "ts": time.time() - 1}))
    (bot / "peers").mkdir()
    (bot / "peers" / "node-b.json").write_text(
        json.dumps({"node": "node-b", "ts": time.time() - 1}))
    (bot / "peers" / "node-f.json").write_text(
        json.dumps({"node": "node-f", "ts": time.time() - 1}))
    c2, out2, _ = _run(bot, tmp_path)
    assert c2 == 0 and out2 == ""
    assert state_path.exists(), "healthy run must keep the alert record"
    assert json.loads(state_path.read_text())["signature"] == first_sig


def test_json_always_prints_even_when_suppressed(tmp_path):
    bot = _broken_bot(tmp_path)
    c1, _, _ = _run(bot, tmp_path, "--json")
    assert c1 == 1
    c2, out2, _ = _run(bot, tmp_path, "--json")
    assert c2 == 0
    payload = json.loads(out2)
    assert payload["problems"]
    assert payload["suppressed"] is True
