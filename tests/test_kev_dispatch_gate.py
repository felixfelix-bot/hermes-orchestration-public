"""Tests for the opt-in realtime Kev dispatch gate."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts" / "fleet"))

import kev_dispatch_gate as g  # noqa: E402

OK = {"cpu": 8, "load1": 0.8, "load_per_cpu": 0.1,
      "mem_available_mb": 8192, "swap_used_pct": 5, "disk_free_gb": 100}
TIGHT = dict(OK, load_per_cpu=5.0)
POLICY = {"max_load_per_cpu": 0.8, "min_mem_available_mb": 1536,
          "max_swap_used_pct": 90}


def _resp(now=0.9, wait=0.1, yield_=0.1):
    return {"model": "jaredpalmer/kev-4b-20260924",
            "answers": {"dispatch_now": {"noul": now},
                        "wait_for_price": {"noul": wait},
                        "yield_to_peer": {"noul": yield_}}}


def _eval(monkeypatch, tmp_path, *, priority=2, met=OK, resp=_resp(), shadow=False):
    monkeypatch.setattr(g, "LOG", tmp_path / "log.jsonl")
    return g.evaluate(priority, "coding", met=met, policy=POLICY,
                      decide_fn=lambda *a, **k: resp, shadow=shadow)


def test_allow(monkeypatch, tmp_path):
    rec = _eval(monkeypatch, tmp_path)
    assert rec["decision"] == "allow"
    assert rec["source"] == "kev"


def test_wait_on_price(monkeypatch, tmp_path):
    rec = _eval(monkeypatch, tmp_path, priority=1,
                resp=_resp(now=0.2, wait=0.9))
    assert rec["decision"] == "wait"


def test_yield_to_peer(monkeypatch, tmp_path):
    rec = _eval(monkeypatch, tmp_path, resp=_resp(yield_=0.9))
    assert rec["decision"] == "yield"


def test_priority4_never_waits(monkeypatch, tmp_path):
    rec = _eval(monkeypatch, tmp_path, priority=4,
                resp=_resp(now=0.1, wait=0.9))
    assert rec["decision"] == "allow"
    assert rec["source"] == "priority"


def test_fallback_when_kev_unavailable(monkeypatch, tmp_path):
    rec = _eval(monkeypatch, tmp_path, met=TIGHT, resp=None)
    assert rec["decision"] == "wait"
    assert rec["source"] == "deterministic"
    rec2 = _eval(monkeypatch, tmp_path, met=OK, resp=None)
    assert rec2["decision"] == "allow"


def test_shadow_always_allows(monkeypatch, tmp_path):
    rec = _eval(monkeypatch, tmp_path, resp=_resp(yield_=0.9), shadow=True)
    assert rec["decision"] == "allow"
    assert rec["shadow_decision"] == "yield"


def test_gate_context_is_passed_to_kev(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "LOG", tmp_path / "log.jsonl")
    seen = {}

    def fake_decide(state, questions, **kw):
        seen["gate"] = state.get("gate")
        return _resp()

    g.evaluate(2, "coding", met=OK, policy=POLICY, decide_fn=fake_decide,
               extra={"gate": {"can_dispatch": True}})
    assert seen["gate"]["can_dispatch"] is True


def test_raw_kanban_priority_is_normalized(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "LOG", tmp_path / "log.jsonl")
    rec = g.evaluate(8, "coding", met=OK, policy=POLICY,
                     decide_fn=lambda *a, **k: _resp(), shadow=True)
    assert rec["priority"] == 2  # default 8 = normal, not urgent
    rec2 = g.evaluate(8, "coding", met=OK, policy=POLICY, urgency="now",
                      decide_fn=lambda *a, **k: _resp(), shadow=True)
    assert rec2["priority"] == 3
    rec3 = g.evaluate(85, "coding", met=OK, policy=POLICY,
                      decide_fn=lambda *a, **k: _resp(), shadow=True)
    assert rec3["priority"] == 4


def test_operator_priority_accepts_explicit_zero_to_four(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "LOG", tmp_path / "log.jsonl")
    for p in range(5):
        rec = g.evaluate(p, "coding", met=OK, policy=POLICY,
                         decide_fn=lambda *a, **k: _resp(), shadow=True)
        assert rec["priority"] == p
