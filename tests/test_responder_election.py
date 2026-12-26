#!/usr/bin/env python3
"""Unit tests for D-129 responder election pure logic."""
from __future__ import annotations

import sys
from pathlib import Path

FL = Path(__file__).resolve().parent.parent / "scripts" / "fleet"
sys.path.insert(0, str(FL))
import responder_election as el  # type: ignore

PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def hb(node="n", load=0.0, total=8000, avail=4000, workers=0, cap=4,
       router_ok=True, ts=100.0):
    return {"node": node, "ts": ts, "load1_per_cpu": load,
            "mem_total_mb": total, "mem_available_mb": avail,
            "hermes_workers": workers, "smoothed_cap": cap, "nproc": 4,
            "router": {"ok": router_ok}}


# ── resource_score ────────────────────────────────────────────────────────────

def test_score_idle_beats_busy():
    idle = el.resource_score(hb(load=0.0))
    busy = el.resource_score(hb(load=0.95))
    check("idle_score_positive", idle > 0.5)
    check("busy_lt_idle", busy < idle)
    check("busy_cpu_bound", abs(busy - 0.05) < 0.011)


def test_score_penalties():
    check("router_down_zero", el.resource_score(hb(router_ok=False)) == 0.0)
    check("low_mem_zero", el.resource_score(hb(avail=500)) == 0.0)
    check("no_hb_zero", el.resource_score(None) == 0.0)
    check("empty_hb_zero", el.resource_score({}) == 0.0)


def test_score_workers():
    free = el.resource_score(hb(workers=0, cap=4))
    loaded = el.resource_score(hb(workers=4, cap=4))
    check("workers_reduce", loaded < free)
    check("workers_zero_spare", loaded == 0.0)


# ── rank ──────────────────────────────────────────────────────────────────────

def test_rank_alive_then_score():
    now = 1000.0
    nodes = [
        {"node": "c", "hb": hb("c", ts=now - 500), "ts": now - 500},  # stale
        {"node": "b", "hb": hb("b", load=0.5, ts=now), "ts": now},
        {"node": "a", "hb": hb("a", load=0.0, ts=now), "ts": now},
    ]
    r = el.rank(nodes, now=now, stale_after_s=120)
    check("rank_alive_first", [x["node"] for x in r] == ["a", "b", "c"])
    check("rank_stale_flagged", r[2]["alive"] is False and r[2]["score"] == 0.0)


def test_rank_tie_break_by_name():
    now = 100.0
    nodes = [{"node": n, "hb": hb(n, ts=now), "ts": now} for n in ("z", "a", "m")]
    r = el.rank(nodes, now=now)
    check("rank_name_tiebreak", [x["node"] for x in r] == ["a", "m", "z"])


# ── choose_leader (sticky + hysteresis) ───────────────────────────────────────

def test_leader_sticky_and_switch():
    ranked = el.rank([{"node": "a", "hb": hb("a", load=0.2), "ts": 1000},
                      {"node": "b", "hb": hb("b", load=0.3), "ts": 1000}],
                     now=1000)
    check("leader_keeps_incumbent", el.choose_leader("a", ranked, 0.15) == "a")
    # b clearly better -> switch
    ranked2 = el.rank([{"node": "a", "hb": hb("a", load=0.9), "ts": 1000},
                       {"node": "b", "hb": hb("b", load=0.0), "ts": 1000}],
                      now=1000)
    check("leader_switches", el.choose_leader("a", ranked2, 0.15) == "b")
    # incumbent gone -> best alive
    ranked3 = el.rank([{"node": "b", "hb": hb("b", load=0.0), "ts": 1000}],
                      now=1000)
    check("leader_replaces_missing", el.choose_leader("a", ranked3) == "b")
    check("leader_no_alive_keeps", el.choose_leader("a", []) == "a")


def test_eligible():
    ranked = el.rank([{"node": "a", "hb": hb("a", workers=4, cap=4), "ts": 1000}],
                     now=1000)
    check("not_eligible_zero", el.eligible(ranked, "a", 0.05) is False)
    ranked2 = el.rank([{"node": "a", "hb": hb("a", load=0.0), "ts": 1000}],
                      now=1000)
    check("eligible_idle", el.eligible(ranked2, "a", 0.05) is True)


# ── pick_winner ───────────────────────────────────────────────────────────────

def test_pick_winner():
    now = 100.0
    claims = [{"node": "a", "headroom": 0.5, "ts": now - 1},
              {"node": "b", "headroom": 0.8, "ts": now - 1}]
    check("winner_headroom", el.pick_winner(claims, now=now) == "b")
    tie = [{"node": "b", "headroom": 0.8, "ts": now - 2},
           {"node": "a", "headroom": 0.8, "ts": now - 1}]
    check("winner_earliest_ts", el.pick_winner(tie, now=now) == "b")
    tie2 = [{"node": "b", "headroom": 0.8, "ts": now - 1},
            {"node": "a", "headroom": 0.8, "ts": now - 1}]
    check("winner_node_tiebreak", el.pick_winner(tie2, now=now) == "a")
    stale = [{"node": "a", "headroom": 0.9, "ts": now - 999}]
    check("winner_ttl_filters", el.pick_winner(stale, now=now, ttl=30) is None)
    check("winner_empty", el.pick_winner([], now=now) is None)
    actor = [{"actor": "a", "headroom": 0.9, "ts": now - 1},
             {"actor": "b", "headroom": 0.2, "ts": now - 1}]
    check("winner_actor_key", el.pick_winner(actor, now=now) == "a")


# ── decide() ──────────────────────────────────────────────────────────────────

def ev_p(pub=None):
    tags = [["p", pub]] if pub else []
    return {"id": "x", "tags": tags, "content": "hi"}


def test_decide_paths():
    me = {"mypub"}
    allk = {"mypub", "peerpub"}
    check("direct", el.decide(ev=ev_p("mypub"), my_pubkeys=me,
                              all_node_pubkeys=allk, leader="other",
                              my_node="n") == "direct")
    check("wait_tag", el.decide(ev=ev_p("peerpub"), my_pubkeys=me,
                                all_node_pubkeys=allk, leader="n",
                                my_node="n") == "wait-tag")
    check("elected", el.decide(ev=ev_p(), my_pubkeys=me,
                               all_node_pubkeys=allk, leader="n",
                               my_node="n") == "elected")
    check("skip_not_leader", el.decide(ev=ev_p(), my_pubkeys=me,
                                       all_node_pubkeys=allk, leader="other",
                                       my_node="n") == "skip")
    check("skip_election_off", el.decide(ev=ev_p(), my_pubkeys=me,
                                         all_node_pubkeys=allk, leader="n",
                                         my_node="n", election=False) == "skip")


def test_tag_helpers():
    check("is_direct", el.is_direct(ev_p("mypub"), {"mypub"}))
    check("not_direct", not el.is_direct(ev_p(), {"mypub"}))
    check("other_node", el.tags_other_node(ev_p("peerpub"), {"mypub"},
                                           {"mypub", "peerpub"}) == "peerpub")
    check("no_other", el.tags_other_node(ev_p(), {"mypub"},
                                         {"mypub"}) is None)


# ── failover ──────────────────────────────────────────────────────────────────

def test_failover_due():
    now = 1000.0
    check("failover_alive_no", el.failover_due(
        {"first_seen": now - 100}, now, 30, tagged_alive=True) is False)
    check("failover_grace_not_yet", el.failover_due(
        {"first_seen": now - 10}, now, 30, tagged_alive=False) is False)
    check("failover_due_now", el.failover_due(
        {"first_seen": now - 31}, now, 30, tagged_alive=False) is True)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print(f"\nALL PASS ({PASS} checks)")
