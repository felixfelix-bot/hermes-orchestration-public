#!/usr/bin/env python3
"""Unit tests for D-131 dispatch gate, CI lease, node-aware CI concurrency."""
from __future__ import annotations

import sys
from pathlib import Path

FL = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FL))
import fleet_dispatch_gate as gate  # type: ignore
import ci_lease  # type: ignore
import ci_concurrency_nodeaware as cc  # type: ignore
import fleet_scheduler as fs  # type: ignore

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


FIT = {"repos": ["r"], "capabilities": [], "exclusions": [], "max_class": "heavy"}


def hb(node, headroom):
    return {"node": node, "headroom_score": headroom, "fit": FIT}


def task(cls="medium", title="do it", repo="r"):
    return {"id": "t", "resource_class": cls, "title": title, "body": "",
            "repo": repo, "requires": [f"repo:{repo}"], "exclusions": []}


# ── dispatch gate ─────────────────────────────────────────────────────────────

def test_gate_yields_to_idle_peer():
    d, why = gate.gate(task(), "me", hb("me", 0.1), [hb("peer", 0.6)], FIT)
    check("gate_yield", d == gate.YIELD and "peer" in why)
    d, _ = gate.gate(task(), "me", hb("me", 0.6), [hb("peer", 0.1)], FIT)
    check("gate_allow", d == gate.ALLOW)
    d, _ = gate.gate(task(), "me", hb("me", 0.5), [hb("peer", 0.55)], FIT)
    check("gate_no_flap", d == gate.ALLOW)


def test_gate_unfit_allows_local():
    t = task(repo="other")
    d, why = gate.gate(t, "me", hb("me", 0.1), [hb("peer", 0.9)], FIT)
    check("gate_unfit_allow", d == gate.ALLOW and "unfit" in why)


# ── ci lease ──────────────────────────────────────────────────────────────────

def test_ci_winner():
    claims = [{"node": "a", "ts": 1.0, "headroom": 0.2},
              {"node": "b", "ts": 2.0, "headroom": 0.8}]
    check("ci_winner_headroom", ci_lease.pick_ci_winner(claims) == "b")
    started = [{"node": "a", "ts": 1.0, "headroom": 0.1, "started": True},
               {"node": "b", "ts": 2.0, "headroom": 0.9}]
    check("ci_winner_started_sticky", ci_lease.pick_ci_winner(started) == "a")
    check("ci_winner_empty", ci_lease.pick_ci_winner([]) is None)


# ── node-aware CI concurrency ─────────────────────────────────────────────────

def test_desired_jobs():
    check("jobs_idle_full", cc.desired_jobs(0.6, 3) == 3)
    check("jobs_busy_zero", cc.desired_jobs(0.0, 3) == 0)
    check("jobs_mid", cc.desired_jobs(0.25, 3) == 2)
    check("jobs_cap", cc.desired_jobs(1.0, 2) == 2)
    check("jobs_min_floor", cc.desired_jobs(0.0, 3, min_jobs=1) == 1)


# ── hold TTL default ──────────────────────────────────────────────────────────

def test_hold_ttl_default():
    check("hold_ttl_positive", fs._hold_ttl() >= 60)


# ── reviewer profile mapping (10.4) ───────────────────────────────────────────

def test_reviewer_profile():
    import fleet_queue as fq
    check("rev_tag", fq.reviewer_profile({"tags": ["reviewer:kimi"]}) == "worker-reviewer-kimi")
    check("rev_body", fq.reviewer_profile({"title": "cold review reviewer:qwen"}) == "worker-reviewer-qwen")
    check("rev_none", fq.reviewer_profile({"title": "normal task"}) is None)
    orig = fs._read
    try:
        fs._read = lambda p, d: ({"worker_profile": "worker-base"}
                                 if str(p) == str(fs.FIT) else orig(p, d))
        check("profile_reviewer", fs._profile_for({"title": "reviewer:kimi review"}) == "worker-reviewer-kimi")
        check("profile_heavy_still", fs._profile_for({"resource_class": "heavy"}) == "worker-heavy")
    finally:
        fs._read = orig


# ── router failover state machine (10.8) ──────────────────────────────────────

def test_router_failover():
    import router_failover_watch as rf
    d = rf.decide("tunnel", True, 0, 0)
    check("rf_ok", d["action"] == "ok" and d["mode"] == "tunnel")
    d = rf.decide("tunnel", False, 2, 0, fail_n=4)
    check("rf_wait", d["action"] == "wait" and d["mode"] == "tunnel" and d["fail_run"] == 3)
    d = rf.decide("tunnel", False, 3, 0, fail_n=4)
    check("rf_failover", d["action"] == "failover" and d["mode"] == "local")
    d = rf.decide("local", False, 0, 0)
    check("rf_local_ok", d["action"] == "local-ok")
    d = rf.decide("local", True, 0, 0, recover_n=2)
    check("rf_failback_wait", d["action"] == "wait" and d["ok_run"] == 1 and d["mode"] == "local")
    d = rf.decide("local", True, 0, 1, recover_n=2)
    check("rf_failback", d["action"] == "failback" and d["mode"] == "tunnel")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"\nALL PASS ({PASS} checks)")
