#!/usr/bin/env python3
"""Unit tests for the max-headroom placement policy + Kalman headroom predictor.

Run:
  python3 -m pytest tests/test_placement_policy.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import placement_policy as pp  # noqa: E402


def _policy(**over) -> dict:
    base = {
        "gateway_hosts": ["node-a"],
        "scopes": ["kanban_worker", "ansible_deploy", "build"],
        "horizon_s": 60,
        "kalman": {"process_noise": 0.002, "measurement_noise": 0.01,
                   "min_samples": 3},
    }
    base.update(over)
    return base


def _rising(n=5, base=0.10, step=0.05):
    return [{"ts": 1000 + i * 120, "headroom": base + i * step} for i in range(n)]


def _falling(n=5, base=0.90, step=0.05):
    return [{"ts": 1000 + i * 120, "headroom": base - i * step} for i in range(n)]


# ── policy loading ───────────────────────────────────────────────────────────

def test_defaults_when_file_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_PLACEMENT_POLICY", str(tmp_path / "nope.json"))
    pol = pp.load_policy()
    assert pol["strategy"] == "kalman_max_headroom"
    assert pol["gateway_hosts"] == []           # permissive when unconfigured
    assert pol["headroom_floor"] == pp.HEADROOM_FLOOR


def test_load_file_merges_over_defaults(tmp_path):
    p = tmp_path / "placement_policy.json"
    p.write_text(json.dumps({"gateway_hosts": ["node-a"], "horizon_s": 30,
                             "margins": {"heavy": 0.2}}))
    pol = pp.load_policy(p)
    assert pol["gateway_hosts"] == ["node-a"]
    assert pol["horizon_s"] == 30
    assert pol["margins"]["heavy"] == 0.2
    assert pol["margins"]["light"] == pp.DEFAULT_MARGINS["light"]  # merged
    assert pol["kalman"]["min_samples"] == pp.DEFAULT_KALMAN["min_samples"]


def test_malformed_file_falls_back(tmp_path):
    p = tmp_path / "placement_policy.json"
    p.write_text("{not json")
    pol = pp.load_policy(p)
    assert pol["strategy"] == pp._DEFAULT["strategy"]


# ── gateway-host eligibility ─────────────────────────────────────────────────

def test_is_gateway_host():
    pol = _policy()
    assert pp.is_gateway_host("node-a", pol) is True
    assert pp.is_gateway_host("node-f", pol) is False
    assert pp.is_gateway_host(None, pol) is False


def test_batch_eligibility_excludes_gateway_host():
    pol = _policy()
    assert pp.batch_eligible("node-f", pol) is True
    assert pp.batch_eligible("node-a", pol) is False
    assert pp.batch_eligible("node-f", pol, scope="unknown-scope") is False


def test_gateway_host_can_be_opted_back_in():
    pol = _policy(gateway_host_batch_eligible=True)
    assert pp.batch_eligible("node-a", pol) is True


# ── Kalman trajectory predictor ──────────────────────────────────────────────

def test_predicts_rising_trajectory_above_last_sample():
    hist = _rising()
    pred = pp.predicted_headroom(hist, _policy(), horizon_s=60)
    assert pred is not None
    assert pred > hist[-1]["headroom"]


def test_predicts_falling_trajectory_below_last_sample():
    hist = _falling()
    pred = pp.predicted_headroom(hist, _policy(), horizon_s=60)
    assert pred is not None
    assert pred < hist[-1]["headroom"]


def test_prediction_clamped_to_unit_interval():
    pred = pp.predicted_headroom(_rising(20, 0.05, 0.1), _policy(), horizon_s=600)
    assert pred is not None and 0.0 <= pred <= 1.0


def test_prediction_needs_min_samples():
    assert pp.predicted_headroom([{"ts": 1.0, "headroom": 0.5}], _policy()) is None
    assert pp.predicted_headroom([], _policy()) is None


def test_prediction_accepts_pair_encoding():
    pairs = [[1000 + i * 120, 0.2 + i * 0.05] for i in range(5)]
    assert pp.predicted_headroom(pairs, _policy(), horizon_s=60) is not None


# ── node expected headroom ───────────────────────────────────────────────────

def test_node_expected_prefers_trajectory_over_current_score():
    h = {"node": "node-f", "headroom_score": 0.10, "headroom_hist": _rising()}
    assert pp.node_expected_headroom(h, _policy(), horizon_s=60) > 0.10


def test_node_expected_falls_back_to_score():
    assert pp.node_expected_headroom({"headroom_score": 0.42}, _policy()) == 0.42


def test_node_expected_uses_precomputed_prediction():
    h = {"headroom_pred_60s": 0.33, "headroom_score": 0.90}
    assert pp.node_expected_headroom(h, _policy()) == 0.33


# ── selection ────────────────────────────────────────────────────────────────

def test_select_excludes_gateway_host():
    cands = [{"node": "node-a", "headroom_score": 0.99},
             {"node": "node-f", "headroom_score": 0.40}]
    assert pp.select_node(cands, _policy()) == "node-f"


def test_select_uses_predicted_trajectory_for_argmax():
    rising = {"node": "node-f", "headroom_score": 0.30,
              "headroom_hist": _rising(6, 0.20, 0.05)}
    flat = {"node": "node-e", "headroom_score": 0.45}
    # node-f's rising trajectory overtakes node-e's higher instantaneous score
    assert pp.select_node([flat, rising], _policy(), horizon_s=300) == "node-f"


def test_select_returns_none_below_floor():
    pol = _policy(headroom_floor=0.5)
    assert pp.select_node([{"node": "node-f", "headroom_score": 0.2}], pol) is None


def test_select_none_when_only_gateway_hosts():
    assert pp.select_node([{"node": "node-a", "headroom_score": 0.9}],
                          _policy()) is None


def test_rank_candidates_best_first_and_eligible_only():
    cands = [{"node": "node-a", "headroom_score": 0.9},
             {"node": "node-f", "headroom_score": 0.4},
             {"node": "node-e", "headroom_score": 0.7}]
    ranked = pp.rank_candidates(cands, _policy())
    assert [n for n, _ in ranked] == ["node-e", "node-f"]


# ── staleness guard (review B3) ──────────────────────────────────────────────

def test_is_fresh_window():
    now = 1_000_000.0
    pol = _policy(peer_stale_after_s=300)
    assert pp.is_fresh({"ts": now - 10}, pol, now) is True
    assert pp.is_fresh({"ts": now - 5000}, pol, now) is False
    assert pp.is_fresh({}, pol, now) is True          # no ts -> fresh (back-compat)


def test_select_node_skips_stale_candidate():
    now = 1_000_000.0
    pol = _policy(peer_stale_after_s=300)
    fresh = {"node": "node-f", "headroom_score": 0.4, "ts": now - 10}
    stale = {"node": "node-e", "headroom_score": 0.9, "ts": now - 5000}
    assert pp.select_node([fresh, stale], pol, now=now) == "node-f"


def test_select_node_none_when_all_stale():
    now = 1_000_000.0
    pol = _policy(peer_stale_after_s=300)
    stale = {"node": "node-f", "headroom_score": 0.9, "ts": now - 5000}
    assert pp.select_node([stale], pol, now=now) is None


def test_rank_candidates_skips_stale():
    now = 1_000_000.0
    pol = _policy(peer_stale_after_s=300)
    cands = [{"node": "node-f", "headroom_score": 0.4, "ts": now},
             {"node": "node-e", "headroom_score": 0.9, "ts": now - 5000}]
    assert [n for n, _ in pp.rank_candidates(cands, pol, now=now)] == ["node-f"]


def test_policy_accessors_fall_back_to_code_defaults():
    assert pp.headroom_floor({}) == pp.HEADROOM_FLOOR
    assert pp.fallback_s({}) == pp.FALLBACK_S
    assert pp.margins({})["heavy"] == pp.DEFAULT_MARGINS["heavy"]
    pol = _policy(headroom_floor=0.2, fallback_s=99, margins={"heavy": 0.3})
    assert pp.headroom_floor(pol) == 0.2
    assert pp.fallback_s(pol) == 99
    assert pp.margins(pol)["heavy"] == 0.3
