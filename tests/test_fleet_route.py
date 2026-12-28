#!/usr/bin/env python3
"""Unit tests for D-130 fleet rebalance + hybrid model cascade."""
from __future__ import annotations

import sys
from pathlib import Path

FL = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FL))
import fleet_queue as fq  # type: ignore
import fleet_scheduler as fs  # type: ignore

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


FIT = {"repos": ["r"], "capabilities": [], "exclusions": [], "max_class": "heavy"}


def hb(node, headroom, fit=None):
    return {"node": node, "headroom_score": headroom, "fit": fit or FIT}


def task(cls="medium", title="do a thing", repo="r", body=""):
    return {"id": "t_1", "resource_class": cls, "title": title,
            "body": body, "repo": repo, "requires": [f"repo:{repo}"],
            "exclusions": [], "created_ts": 0.0}


# ── is_heavy_or_coding (profile selection) ────────────────────────────────────

def test_is_heavy_or_coding():
    check("heavy_class", fq.is_heavy_or_coding(task("heavy")) is True)
    check("coding_title", fq.is_heavy_or_coding(task("medium", "implement API parser")) is True)
    check("docs_title", fq.is_heavy_or_coding(task("medium", "update readme")) is False)
    check("light_docs", fq.is_heavy_or_coding(task("light", "changelog")) is False)


def test_profile_for():
    orig = fs._read
    try:
        fs._read = lambda p, d: ({"worker_profile": "worker-base"}
                                 if str(p) == str(fs.FIT) else orig(p, d))
        check("profile_heavy", fs._profile_for(task("heavy")) == "worker-heavy")
        check("profile_coding", fs._profile_for(task("medium", "fix bug")) == "worker-heavy")
        check("profile_light", fs._profile_for(task("light", "readme")) == "worker-base")
    finally:
        fs._read = orig


# ── route(): deferral + idle-peer bias ────────────────────────────────────────

def test_route_defers_to_idle_peer():
    t = task("medium")
    dec, why = fq.route(t, hb("me", 0.10), [hb("peer", 0.60)], FIT, now=1000.0)
    check("route_defer_medium", dec == "defer" and "peer" in why)
    dec, _ = fq.route(t, hb("me", 0.60), [hb("peer", 0.10)], FIT, now=1000.0)
    check("route_claim_when_idle", dec == "claim")
    # close scores within margin -> claim (no flapping)
    dec, _ = fq.route(t, hb("me", 0.50), [hb("peer", 0.55)], FIT, now=1000.0)
    check("route_no_flap_within_margin", dec == "claim")


def test_route_unfit_skips():
    t = task("medium", repo="other")
    dec, why = fq.route(t, hb("me", 0.60), [], FIT, now=1000.0)
    check("route_unfit_skip", dec == "skip" and "unfit" in why)


# ── resolve_claims(): resource-aware lease ────────────────────────────────────

def test_resolve_claims_headroom():
    claims = {"t": [{"node": "a", "ts": 1.0, "headroom": 0.1},
                    {"node": "b", "ts": 2.0, "headroom": 0.5}]}
    check("winner_headroom", fq.resolve_claims(claims)["t"] == "b")
    tie = {"t": [{"node": "b", "ts": 2.0, "headroom": 0.5},
                 {"node": "a", "ts": 1.0, "headroom": 0.5}]}
    check("winner_tie_ts", fq.resolve_claims(tie)["t"] == "a")
    legacy = {"t": [{"node": "b", "ts": 2.0}, {"node": "a", "ts": 1.0}]}
    check("winner_backcompat_ts", fq.resolve_claims(legacy)["t"] == "a")


def test_resolve_claims_started_sticky():
    claims = {"t": [{"node": "a", "ts": 1.0, "headroom": 0.1, "started": True},
                    {"node": "b", "ts": 2.0, "headroom": 0.9}]}
    check("started_sticky_no_preempt", fq.resolve_claims(claims)["t"] == "a")


# ── should_yield(): no-kill rebalance ─────────────────────────────────────────

def test_should_yield():
    t = task("medium")
    check("yield_to_idle", fq.should_yield(t, hb("me", 0.10),
                                           [hb("peer", 0.60)], FIT, 1000.0) == "peer")
    check("no_yield_when_busy_peer", fq.should_yield(t, hb("me", 0.60),
                                                     [hb("peer", 0.10)], FIT, 1000.0) is None)
    check("yield_ignores_unfit", fq.should_yield(
        task("medium", repo="r"), hb("me", 0.10),
        [hb("peer", 0.60, {"repos": ["x"], "capabilities": [], "exclusions": [],
                           "max_class": "heavy"})], FIT, 1000.0) is None)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"\nALL PASS ({PASS} checks)")
