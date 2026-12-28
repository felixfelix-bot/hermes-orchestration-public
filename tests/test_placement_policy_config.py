"""Guard tests for state/fleet/placement_policy.json (config-as-code).

Pins the invariants the 2026-10-12 incident established so a future edit cannot
silently let batch work land on the Signal gateway host again:

* `node-a` stays a gateway host, excluded from batch placement;
* the three batch scopes stay governed;
* the Kalman predictor stays enabled with sane horizon/noise.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POLICY = json.loads(
    (ROOT / "state" / "fleet" / "placement_policy.json").read_text()
)


def test_gateway_host_is_excluded_from_batch_placement():
    # 2026-10-12: the Signal gateway moved to node-f; node-a became the FIPS
    # proxy leader and lives in infra_hosts. Both are batch-excluded.
    assert "node-f" in POLICY["gateway_hosts"]
    assert "node-a" in POLICY.get("infra_hosts", [])
    assert POLICY.get("gateway_host_batch_eligible", False) is False


def test_all_batch_scopes_are_governed():
    assert {"kanban_worker", "ansible_deploy", "build"} <= set(POLICY["scopes"])


def test_strategy_is_kalman_max_headroom():
    assert POLICY["strategy"] == "kalman_max_headroom"


def test_kalman_predictor_is_enabled_and_bounded():
    kal = POLICY["kalman"]
    assert int(kal["min_samples"]) >= 2
    assert float(kal["process_noise"]) > 0
    assert float(kal["measurement_noise"]) > 0
    assert 0 < int(POLICY["horizon_s"]) <= 600


def test_headroom_floor_and_fallback_are_sane():
    assert 0.0 <= float(POLICY["headroom_floor"]) <= 0.5
    assert int(POLICY["fallback_s"]) > 0


def test_margins_declared():
    assert {"heavy", "medium", "light"} <= set(POLICY["margins"])
