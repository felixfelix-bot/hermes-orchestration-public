#!/usr/bin/env python3
"""Unit tests for fleet_queue pure logic (K). Run:
  python3 -m pytest scripts/fleet/test_fleet_queue.py -q
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent


@pytest.fixture(autouse=True)
def _no_placement_policy(tmp_path, monkeypatch):
    """Keep these pure-logic tests deterministic regardless of whether a real
    ``placement_policy.json`` is deployed on this machine (review B1): route()
    must be exercised against the permissive defaults, so a gateway-host policy
    cannot silently change the expected decision."""
    monkeypatch.setenv("HERMES_PLACEMENT_POLICY", str(tmp_path / "none.json"))


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


fq = _load("fleet_queue")

FIT_CANARY = {"node": "node-a", "repos": ["market", "fips"], "capabilities": ["canary"],
              "exclusions": [], "max_class": "heavy"}
FIT_STABLE = {"node": "node-b", "repos": ["market"], "capabilities": [],
              "exclusions": ["canary-only"], "max_class": "heavy"}


def _task(**kw):
    d = {"resource_class": "medium", "requires": [], "exclusions": [],
         "repo": "", "created_ts": 0.0}
    d.update(kw)
    return d


def test_classify_heavy():
    t = fq.classify("market", "market", "Run full test suite and build", "")
    assert t["resource_class"] == "heavy"


def test_classify_light():
    t = fq.classify("admin", "x", "Update the README docs", "")
    assert t["resource_class"] == "light"


def test_classify_default_medium():
    t = fq.classify("market", "market", "Add a small helper", "")
    assert t["resource_class"] == "medium"


def test_classify_explicit_override_and_tags():
    t = fq.classify("market", "market", "whatever", "", explicit_tags="repo:market,exclude:canary-only",
                    explicit_class="light")
    assert t["resource_class"] == "light"
    assert "repo:market" in t["requires"]
    assert "canary-only" in t["exclusions"]


def test_fit_ok_missing_repo():
    ok, why = fq.fit_ok(FIT_STABLE, _task(requires=["repo:fips"]))
    assert not ok and "missing" in why


def test_fit_ok_exclusion():
    ok, why = fq.fit_ok(FIT_STABLE, _task(exclusions=["canary-only"]))
    assert not ok and "excluded" in why


def test_fit_ok_ok():
    ok, _ = fq.fit_ok(FIT_CANARY, _task(requires=["repo:market"]))
    assert ok


def test_fit_ok_empty_profile_is_unfit():
    """Fail closed (2026-10-09): a node with no fit profile is unmaterialized and
    must not claim offload work (it would spawn a worker that cannot run and the
    card would be written back `blocked`)."""
    ok, why = fq.fit_ok({}, _task())
    assert not ok and why == "no-fit-profile"


def test_should_yield_ignores_unfit_peer():
    """A hot node must not yield a card to a peer with no fit profile."""
    me = {"node": "node-a", "headroom_score": 0.1}
    peer = {"node": "node-f", "headroom_score": 0.95, "fit": {}}
    assert fq.should_yield(_task(), me, [peer], FIT_CANARY, now=0) is None


def test_should_yield_picks_fitting_peer():
    me = {"node": "node-a", "headroom_score": 0.1}
    peer = {"node": "node-b", "headroom_score": 0.95, "fit": FIT_STABLE}
    assert fq.should_yield(_task(requires=["repo:market"]), me, [peer],
                           FIT_CANARY, now=0) == "node-b"


def test_route_heavy_defers_to_higher_headroom_peer():
    me = {"node": "node-a", "headroom_score": 0.2}
    peer = {"node": "node-b", "headroom_score": 0.6, "fit": FIT_STABLE}
    dec, why = fq.route(_task(resource_class="heavy", requires=["repo:market"],
                              created_ts=0), me, [peer], FIT_CANARY, now=100)
    assert dec == "defer", why


def test_route_heavy_claims_when_local_best():
    me = {"node": "node-a", "headroom_score": 0.8}
    peer = {"node": "node-b", "headroom_score": 0.2, "fit": FIT_STABLE}
    dec, why = fq.route(_task(resource_class="heavy", requires=["repo:market"],
                              created_ts=0), me, [peer], FIT_CANARY, now=100)
    assert dec == "claim", why


def test_route_heavy_fallback_after_timeout():
    me = {"node": "node-a", "headroom_score": 0.2}
    peer = {"node": "node-b", "headroom_score": 0.6, "fit": FIT_STABLE}
    dec, why = fq.route(_task(resource_class="heavy", requires=["repo:market"],
                              created_ts=0), me, [peer], FIT_CANARY, now=2000)
    assert dec == "claim", why


def test_route_skip_when_unfit():
    me = {"node": "node-b", "headroom_score": 0.9}
    dec, why = fq.route(_task(requires=["repo:fips"]), me, [], FIT_STABLE, now=0)
    assert dec == "skip", why


def test_route_light_claims_with_headroom():
    me = {"node": "node-a", "headroom_score": 0.5}
    dec, _ = fq.route(_task(resource_class="light"), me, [], FIT_CANARY, now=0)
    assert dec == "claim"


def test_resolve_claims_earliest_then_hostname():
    claims = {"t1": [{"node": "node-b", "ts": 5}, {"node": "node-a", "ts": 3}]}
    assert fq.resolve_claims(claims)["t1"] == "node-a"
    claims2 = {"t2": [{"node": "node-b", "ts": 3}, {"node": "node-a", "ts": 3}]}
    assert fq.resolve_claims(claims2)["t2"] == "node-a"  # hostname tie-break


if __name__ == "__main__":
    import sys
    os.environ["HERMES_PLACEMENT_POLICY"] = "/nonexistent/placement_policy.json"
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn(); print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1; print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
