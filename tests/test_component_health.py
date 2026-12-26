#!/usr/bin/env python3
"""Contract tests for the component-health self-heal loop.

Pins: the component contract (now including state_db), the guard's
strike/cooldown decisions, that timer faults are alert-only, and that the
component repair verbs are registered on the remediation ladder.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


health = _load("fleet_component_health", FLEET / "fleet_component_health.py")
guard = _load("fleet_component_guard", FLEET / "fleet_component_guard.py")
remediate = _load("fleet_remediate", FLEET / "fleet_remediate.py")

COMPONENTS = {"gateway", "workers", "kanban_sync", "responder", "fips", "timers",
              "state_db"}


def test_components_are_defined():
    assert set(health.PROBES) == COMPONENTS


def test_each_probe_returns_a_status():
    for name, fn in health.PROBES.items():
        out = fn()
        assert isinstance(out, dict), name
        assert out.get("status") in ("ok", "degraded", "down"), (name, out)


def test_probe_all_shape():
    res = health.probe_all()
    assert set(res["components"]) == COMPONENTS
    assert "node" in res and "ts" in res


def test_guard_acts_only_after_strikes(tmp_path, monkeypatch):
    (tmp_path / "gateway_enabled").touch()
    monkeypatch.setattr(guard, "BOT", tmp_path)
    state: dict = {}
    down = {"components": {"gateway": {"status": "down", "detail": "x"}}}
    assert guard.decide(down, state) == []          # strike 1
    acts = guard.decide(down, state)                # strike 2 -> act
    assert acts and acts[0]["component"] == "gateway"
    assert acts[0]["action"] == "restart-gateway"


def test_guard_alert_only_for_timers():
    state: dict = {}
    bad = {"components": {"timers": {"status": "degraded", "detail": "stale"}}}
    guard.decide(bad, state)
    acts = guard.decide(bad, state)
    assert acts and acts[0]["action"] == "notify"   # timers have no repair verb


def test_guard_cooldown_suppresses_repeat():
    now = 1_000_000.0
    state = {"gateway": {"bad_streak": guard.STRIKES - 1, "last_action_ts": now}}
    down = {"components": {"gateway": {"status": "down", "detail": "x"}}}
    # bad_streak would reach STRIKES, but cooldown (now-last < COOLDOWN_S) blocks.
    assert guard.decide(down, state, now=now) == []


def test_guard_healthy_resets_streak():
    state = {"gateway": {"bad_streak": 5, "last_action_ts": 0}}
    ok = {"components": {"gateway": {"status": "ok"}}}
    assert guard.decide(ok, state) == []
    assert state["gateway"]["bad_streak"] == 0


def test_component_repair_verbs_registered():
    for verb in ("restart-gateway", "resync-kanban", "re-elect-responder",
                 "restart-fips", "reap-stale", "repair-state-db"):
        assert verb in remediate.ACTIONS, verb
        assert verb in remediate.LEVEL, verb


def test_state_db_component_maps_to_repair_verb():
    assert guard.COMPONENT_ACTION["state_db"] == "repair-state-db"


def test_non_destructive_repairs_still_fire_on_degraded(tmp_path, monkeypatch):
    """The degraded-alert-only rule is scoped to the destructive verb.

    `fips`/`kanban_sync`/`responder`/`workers` read `degraded` as "impaired", and
    their verbs (restart-fips, resync-kanban, re-elect-responder, reap-stale) are
    safe to run on that. Widening the state_db rule to them would silence real
    repairs, so pin that they keep acting on `degraded`.
    """
    monkeypatch.setattr(guard, "BOT", tmp_path)
    for name, verb in (("fips", "restart-fips"),
                       ("kanban_sync", "resync-kanban"),
                       ("responder", "re-elect-responder"),
                       ("workers", "reap-stale")):
        state: dict = {}
        bad = {"components": {name: {"status": "degraded", "detail": "impaired"}}}
        guard.decide(bad, state)
        acts = guard.decide(bad, state)
        assert [a["action"] for a in acts] == [verb], (name, acts)


def test_state_db_probe_reads_health_state(tmp_path, monkeypatch):
    """A corrupt verdict in state_db_health.json surfaces as `down` so the guard
    can repair it; a missing file is `ok` (nothing to do)."""
    monkeypatch.setattr(health, "BOT", tmp_path)
    assert health.probe_state_db()["status"] == "ok"
    (tmp_path / "state_db_health.json").write_text(
        '{"ts": 9999999999, "status": "down", "corrupt": ["manager"]}')
    out = health.probe_state_db()
    assert out["status"] == "down"
    assert "manager" in out["corrupt"]


def test_state_db_probe_degrades_on_unclassifiable_never_down(tmp_path, monkeypatch):
    """t_495b797b: an unclassifiable store must not read `ok` (the blindness) and
    must not read `down` either.

    `down` maps to the repair-state-db verb, and rebuilding a store we have not
    proven damaged is how a healthy multi-GB store gets replaced — this host has
    already lost transcript windows to two such rebuilds.
    """
    monkeypatch.setattr(health, "BOT", tmp_path)
    (tmp_path / "state_db_health.json").write_text(json.dumps({
        "ts": 9_999_999_999, "status": "ok", "corrupt": [],
        "unknown": ["manager"], "unclassifiable": ["manager"],
        "unknown_streak": {"manager": 4}}))
    out = health.probe_state_db()
    assert out["status"] == "degraded"
    assert out["unclassifiable"] == ["manager"]
    assert out["status"] != "down", "degraded must not trigger repair-state-db"
    assert guard.COMPONENT_ACTION["state_db"] == "repair-state-db"


def test_guard_never_reaches_repair_state_db_on_degraded(tmp_path, monkeypatch):
    """The claim above is about the GUARD, not just about the probe's status word.

    `probe_state_db()` returning `degraded` is only half the control: the guard's
    `decide()` treats `degraded` as bad and then looks the verb up in
    `COMPONENT_ACTION`, where `state_db` -> `repair-state-db` (the L5 loss-aware
    rebuild). Returning `degraded` therefore does NOT by itself keep an
    unclassifiable store away from the destructive verb — only `down` was ever
    distinguished, and `degraded` walks straight into the same action. Observed
    by driving the real `decide()`: two ticks of `degraded` produced
    `{"component": "state_db", "action": "repair-state-db", "reason":
    "state_db degraded"}`.

    An unproven verdict must be ALERT-ONLY, so this pins the action the guard
    produces, not the status the probe reports.
    """
    (tmp_path / "gateway_enabled").touch()
    monkeypatch.setattr(guard, "BOT", tmp_path)
    state: dict = {}
    degraded = {"components": {"state_db": {
        "status": "degraded", "age_s": 30.0, "unknown": ["manager"],
        "unclassifiable": ["manager"],
        "detail": "state.db unclassifiable: manager"}}}
    acts: list = []
    for _ in range(guard.STRIKES):
        acts = guard.decide(degraded, state)
    assert acts, "an unclassifiable store must still surface in the ledger"
    assert [a["action"] for a in acts] == ["notify"], (
        f"degraded state_db must be alert-only, got {acts}")
    assert not any(a.get("action") == "repair-state-db" for a in acts)


def test_state_db_probe_stale_stays_ok_even_if_unclassifiable(tmp_path, monkeypatch):
    """Staleness is a timer fault, not DB damage: it must never escalate to a
    repair verb, and it is checked before the unclassifiable branch."""
    monkeypatch.setattr(health, "BOT", tmp_path)
    (tmp_path / "state_db_health.json").write_text(json.dumps({
        "ts": 1, "status": "ok", "corrupt": [],
        "unclassifiable": ["manager"]}))
    out = health.probe_state_db()
    assert out["status"] == "ok"
    assert "stale" in out["detail"]



def test_fleet_kill_switch_config_disables_repair(tmp_path, monkeypatch):
    cfg = tmp_path / "component_repair.json"
    cfg.write_text('{"enabled": false, "strikes": 5}')
    monkeypatch.setattr(guard, "CONFIG", cfg)
    try:
        guard.load_config()
        assert guard.ENABLED is False
        assert guard.STRIKES == 5
    finally:
        guard.ENABLED = True
        guard.STRIKES = 2


def test_guard_skips_gateway_when_not_owner(tmp_path, monkeypatch):
    """A non-owner host must not report/restart a deliberately stopped gateway."""
    monkeypatch.setattr(guard, "BOT", tmp_path)
    state: dict = {}
    down = {"components": {"gateway": {"status": "down", "detail": "x"}}}
    assert guard.decide(down, state) == []
    assert guard.decide(down, state) == []
    assert state["gateway"]["bad_streak"] == 0

    (tmp_path / "gateway_enabled").touch()
    assert guard.decide(down, state) == []
    acts = guard.decide(down, state)
    assert acts and acts[0]["action"] == "restart-gateway"


def test_remediate_refuses_restart_gateway_without_owner_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(remediate, "BOT", tmp_path)
    monkeypatch.setattr(remediate, "_worker_pids", lambda: [])
    out = remediate.act_restart_gateway("test")
    assert "skipped" in out and "gateway_enabled" in out

    (tmp_path / "gateway_enabled").touch()

    class _R:
        returncode = 0

    monkeypatch.setattr(remediate.subprocess, "run", lambda *a, **k: _R())
    assert remediate.act_restart_gateway("test") == "restart-gateway rc=0"
