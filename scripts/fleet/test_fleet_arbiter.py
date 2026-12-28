#!/usr/bin/env python3
"""Unit tests for the fleet prevention/arbiter decision core (H.8).

Pure-function tests only — no network, no live sentinels. Run:
  python3 -m pytest scripts/fleet/test_fleet_arbiter.py -q
or standalone:
  python3 scripts/fleet/test_fleet_arbiter.py
"""
from __future__ import annotations

import importlib.util
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


arb = _load("fleet_arbiter")
health = _load("fleet_health")
lkg = _load("fleet_lkg")

CAPS = dict(arb.DEFAULTS)
CAPS.update({"max_load_per_cpu": 0.8, "min_mem_available_mb": 1536,
             "max_workers": 2, "storm_ticks": 2, "clean_ticks": 2,
             "max_actions": 3, "action_window_s": 1800, "cooldown_s": 300,
             "quarantine_cycles": 4, "quarantine_window_s": 21600})


def _beat(node="n1", role="canary", workers=0, load=0.1, mem=6000, waste=0.0,
          ts=None, **kw):
    d = {"node": node, "role": role, "ts": ts or time.time(),
         "hermes_workers": workers, "load1_per_cpu": load,
         "mem_available_mb": mem, "waste_ratio": waste}
    d.update(kw)
    return d


def test_classify_healthy():
    a = arb.classify(_beat(), CAPS, time.time())
    assert a["state"] == "HEALTHY"
    assert a["reasons"] == []


def test_classify_capacity_is_soft_not_storm():
    # OPERATOR POLICY 2026-09-13: at-capacity is normal, not a runaway.
    a = arb.classify(_beat(workers=5), CAPS, time.time())
    assert a["state"] == "SUSPECT"


def test_classify_waste_is_soft_not_storm():
    # High waste/burn is ALERT-ONLY; it never freezes dispatch.
    a = arb.classify(_beat(waste=9.0), CAPS, time.time())
    assert a["state"] == "SUSPECT"


def test_classify_runaway_load_is_storm():
    a = arb.classify(_beat(load=13.0), CAPS, time.time())
    assert a["state"] == "STORM"


def test_classify_suspect_stale():
    a = arb.classify(_beat(ts=time.time() - 99999), CAPS, time.time())
    assert a["state"] == "SUSPECT"


def test_classify_quarantine_flag():
    a = arb.classify(_beat(quarantined=True), CAPS, time.time())
    assert a["state"] == "QUARANTINE"


def test_classify_excluded():
    a = arb.classify(_beat(role="excluded"), CAPS, time.time())
    assert a["state"] == "HEALTHY"


def test_decide_hysteresis():
    state = {}
    now = time.time()
    hs = [_beat(load=13.0)]
    assert arb.decide(hs, CAPS, state, "n1", now) == []      # tick 1: no act
    out = arb.decide(hs, CAPS, state, "n1", now + 1)         # tick 2: act
    assert any(i["action"] in ("freeze", "drain") for i in out)


def test_decide_dampening_cooldown():
    state = {}
    now = time.time()
    hs = [_beat(load=13.0)]
    arb.decide(hs, CAPS, state, "n1", now)
    out = arb.decide(hs, CAPS, state, "n1", now + 1)
    act1 = [i for i in out if i["level"] > 0]
    assert act1, "expected an action on tick 2"
    out2 = arb.decide(hs, CAPS, state, "n1", now + 2)
    assert out2 and out2[0]["action"] == "hold" and "cooldown" in out2[0]["reason"]


def test_decide_quarantine_after_cycles():
    state = {}
    seen = []
    base = time.time()
    for ep in range(4):
        t = base + ep * 1000
        arb.decide([_beat(load=13.0, ts=t)], CAPS, state, "n1", t)
        seen += arb.decide([_beat(load=13.0, ts=t + 1)], CAPS, state, "n1", t + 1)
        arb.decide([_beat(ts=t + 2)], CAPS, state, "n1", t + 2)
        seen += arb.decide([_beat(ts=t + 3)], CAPS, state, "n1", t + 3)
    assert any(i["action"] == "quarantine" for i in seen), seen
    assert len(state["n1"]["cycles"]) >= CAPS["quarantine_cycles"]


def test_decide_peer_only_healthy_actor():
    state = {}
    now = time.time()
    # n1 is unhealthy, peer p is unhealthy -> n1 must NOT act on peer p.
    hs = [_beat(node="n1", load=13.0), _beat(node="p", role="stable", load=13.0)]
    for _ in range(2):
        out = arb.decide(hs, CAPS, state, "n1", now)
        now += 1
    assert not any(i["target"] == "p" and i["level"] > 0 for i in out)


def test_decide_peer_stable_actor_wins():
    state = {}
    now = time.time()
    # self (canary) healthy, peer stable unhealthy: stable has priority; but the
    # healthy self is the only healthy node, so it may act on the peer.
    hs = [_beat(node="me", role="canary"), _beat(node="p", role="stable", load=13.0)]
    out = []
    for _ in range(2):
        out = arb.decide(hs, CAPS, state, "me", now)
        now += 1
    assert any(i["target"] == "p" and i["level"] > 0 for i in out)


def test_waste_ratio_with_units():
    health.HISTORY = Path("/nonexistent/fleet_health_history.json")  # hermetic
    r, reason, cpu = health._waste_ratio(2.0, 4)
    assert cpu == 0.5 and r >= 1.0


def test_waste_ratio_idle_zero():
    health.HISTORY = Path("/nonexistent/fleet_health_history.json")
    r, reason, cpu = health._waste_ratio(0.01, 0)
    assert r == 0.0 and cpu == 0.0


def test_waste_ratio_no_units_high_spend():
    health.HISTORY = Path("/nonexistent/fleet_health_history.json")
    r, reason, cpu = health._waste_ratio(5.0, 0)
    assert r > 1.0


def test_lkg_excludes_secrets_and_tooling(tmp_path):
    assert lkg._excluded(tmp_path / ".env")
    assert lkg._excluded(tmp_path / "x.nsec")
    assert lkg._excluded(tmp_path / "fleet_health.py")
    assert lkg._excluded(tmp_path / "foo.sh.bak-1")
    assert not lkg._excluded(tmp_path / "regular.sh")


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if "tmp_path" in fn.__code__.co_varnames:
                    import tempfile
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"FAIL {name}: {exc}")
    sys.exit(1 if failed else 0)
