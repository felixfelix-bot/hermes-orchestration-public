#!/usr/bin/env python3
"""Tests for the WS2B liveness-bounded failover policy."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
if str(FLEET) not in sys.path:
    sys.path.insert(0, str(FLEET))

import router_failover as rf  # noqa: E402


def _p(**kw):
    base = dict(enabled=True, pin="node-a", standby="node-f",
                failover_after_s=60, recover_after_s=120,
                require_warm_state=True, standby_credentialed=True)
    base.update(kw)
    return rf.Policy(**base)


def test_disabled_is_inert():
    d = rf.decide(_p(enabled=False), pin_reachable=False, pin_down_s=999,
                  pin_up_s=0, standby_fresh=True, standby_warm=True,
                  standby_credentialed=True, local_credentialed=True)
    assert d.act == "disabled" and not d.promote


def test_pin_reachable_follows():
    d = rf.decide(_p(), pin_reachable=True, pin_down_s=0, pin_up_s=5,
                  standby_fresh=True, standby_warm=True,
                  standby_credentialed=True, local_credentialed=False)
    assert d.act == "follow_pin" and d.leader == "node-a"


def test_pin_down_below_threshold_holds():
    d = rf.decide(_p(), pin_reachable=False, pin_down_s=30, pin_up_s=0,
                  standby_fresh=True, standby_warm=True,
                  standby_credentialed=True, local_credentialed=False)
    assert d.act == "hold" and not d.promote


def test_promotes_only_warm_credentialed_standby():
    d = rf.decide(_p(), pin_reachable=False, pin_down_s=90, pin_up_s=0,
                  standby_fresh=True, standby_warm=True,
                  standby_credentialed=True, local_credentialed=False)
    assert d.act == "promote_standby" and d.leader == "node-f"
    assert d.promote and d.bump_epoch


def test_cold_or_uncredentialed_standby_holds():
    cold = rf.decide(_p(), pin_reachable=False, pin_down_s=90, pin_up_s=0,
                     standby_fresh=True, standby_warm=False,
                     standby_credentialed=True, local_credentialed=False)
    assert cold.act == "hold" and "Kalman" in cold.reason
    no_cred = rf.decide(_p(standby_credentialed=False), pin_reachable=False,
                        pin_down_s=90, pin_up_s=0, standby_fresh=True,
                        standby_warm=True, standby_credentialed=False,
                        local_credentialed=False)
    assert no_cred.act == "hold" and "credential" in no_cred.reason


def test_override_recovery_requires_hysteresis():
    held = rf.decide(_p(), pin_reachable=True, pin_down_s=0, pin_up_s=30,
                     standby_fresh=True, standby_warm=True,
                     standby_credentialed=True, local_credentialed=False,
                     current_override="node-f")
    assert held.act == "hold" and held.leader == "node-f"
    back = rf.decide(_p(), pin_reachable=True, pin_down_s=0, pin_up_s=121,
                     standby_fresh=True, standby_warm=True,
                     standby_credentialed=True, local_credentialed=False,
                     current_override="node-f")
    assert back.act == "follow_pin" and back.clear_override


def test_override_kept_while_pin_down():
    d = rf.decide(_p(), pin_reachable=False, pin_down_s=300, pin_up_s=0,
                  standby_fresh=False, standby_warm=False,
                  standby_credentialed=False, local_credentialed=False,
                  current_override="node-f")
    assert d.act == "hold" and d.leader == "node-f"


def test_break_glass_requires_local_credentials():
    p = _p(standby="", break_glass_enabled=True,
           break_glass_require_local_credentials=True, standby_credentialed=False)
    no = rf.decide(p, pin_reachable=False, pin_down_s=90, pin_up_s=0,
                   standby_fresh=False, standby_warm=False,
                   standby_credentialed=False, local_credentialed=False)
    assert no.act == "hold"
    yes = rf.decide(p, pin_reachable=False, pin_down_s=90, pin_up_s=0,
                    standby_fresh=False, standby_warm=False,
                    standby_credentialed=False, local_credentialed=True)
    assert yes.act == "break_glass" and yes.leader == "local"


def test_override_roundtrip_and_ttl(tmp_path):
    p = tmp_path / "router_leader.json"
    rf.write_override("node-f", 3, "test", path=p)
    got = rf.read_override(path=p, now=1e12)
    assert got is None  # old timestamp
    fresh = rf.read_override(path=p, now=json.loads(p.read_text())["ts"] + 1)
    assert fresh["leader"] == "node-f" and fresh["epoch"] == 3
    rf.clear_override(path=p)
    assert not p.exists()


def test_warm_state_manifest(tmp_path):
    d = tmp_path / "snapshots" / "20260101T000000Z"
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({
        "ts": 1000, "db": {"api_calls_count": 12}}))
    assert rf.warm_state_ok(tmp_path / "snapshots", max_age_s=10, now=1005)
    assert not rf.warm_state_ok(tmp_path / "snapshots", max_age_s=10, now=2000)


def test_load_policy_defaults_disabled(tmp_path):
    p = rf.load_policy(config_path=tmp_path / "missing.yaml",
                       router_json=tmp_path / "missing.json")
    assert p.enabled is False and p.standby == ""


def test_quorum_blocks_isolated_promotion():
    p = _p(voters=("node-a", "node-f", "node-b"), quorum=2)
    d = rf.decide(p, pin_reachable=False, pin_down_s=90, pin_up_s=0,
                  standby_fresh=True, standby_warm=True,
                  standby_credentialed=True, local_credentialed=False,
                  fresh_voters=1)
    assert d.act == "hold" and "quorum" in d.reason
    ok = rf.decide(p, pin_reachable=False, pin_down_s=90, pin_up_s=0,
                   standby_fresh=True, standby_warm=True,
                   standby_credentialed=True, local_credentialed=False,
                   fresh_voters=2)
    assert ok.act == "promote_standby"
