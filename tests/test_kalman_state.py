#!/usr/bin/env python3
"""Round-trip tests for durable Kalman state (WS2A)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "engine" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import kalman_state as ks  # noqa: E402
from consumption_kalman import ConsumptionKalman  # noqa: E402
from demand_kalman import DemandKalman  # noqa: E402
from price_kalman import PriceKalman  # noqa: E402


def test_price_kalman_roundtrip():
    pk = PriceKalman()
    for i in range(6):
        pk.update(0.10 + i * 0.01)
    restored = PriceKalman.from_state(pk.to_state())
    assert abs(restored.base_rate - pk.base_rate) < 1e-12
    assert abs(restored.velocity - pk.velocity) < 1e-12
    assert restored._updates == pk._updates


def test_consumption_kalman_roundtrip():
    ck = ConsumptionKalman(measurement_noise=1000)
    for i in range(6):
        ck.update(1000 + i * 10)
    restored = ConsumptionKalman.from_state(ck.to_state())
    assert abs(restored.burn_rate - ck.burn_rate) < 1e-9
    assert abs(restored.tokens_used - ck.tokens_used) < 1e-9
    assert restored.update_count == ck.update_count
    assert restored.is_initialized == ck.is_initialized


def test_demand_kalman_roundtrip():
    dk = DemandKalman()
    for i in range(6):
        dk.update(1 + i, 100 - i)
    restored = DemandKalman.from_state(dk.to_state())
    assert abs(restored.slope - dk.slope) < 1e-12
    assert abs(restored.intercept - dk.intercept) < 1e-12
    assert restored.update_count == dk.update_count


def test_snapshot_write_read_apply(tmp_path):
    pk = PriceKalman()
    pk.update(0.2)
    ck = ConsumptionKalman()
    ck.update(500)
    providers = {"lane-a": {"price_kalman": pk, "consumption_kalman": ck}}
    path = tmp_path / "kalman_state.json"
    state = ks.write_state(providers, path=path, epoch=7)
    assert state["leader_epoch"] == 7
    loaded = ks.read_state(path)
    assert loaded is not None and ks.state_age_s(loaded) is not None
    out = ks.apply_state({}, loaded)
    assert abs(out["lane-a"]["price_kalman"].base_rate - pk.base_rate) < 1e-12
    assert out["lane-a"]["consumption_kalman"].burn_rate == ck.burn_rate
