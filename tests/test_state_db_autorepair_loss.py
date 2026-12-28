#!/usr/bin/env python3
"""Loss-aware auto-repair: availability-first partial apply (2026-10-08)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_load("state_db_health", FLEET / "state_db_health.py")
repair = _load("state_db_autorepair", FLEET / "state_db_autorepair.py")


def _best(loss: bool, msgs: int) -> dict:
    return {"verified": True, "healthy": True,
            "loss_detected": loss, "messages": msgs}


def test_defaults_allow_lossy_with_floor():
    assert repair.DEFAULTS["allow_lossy"] is True
    assert repair.DEFAULTS["min_recovered_messages"] > 0


def test_lossy_within_floor_applies():
    pol = dict(repair.DEFAULTS)
    ok, why = repair.may_apply(pol, _best(True, pol["min_recovered_messages"] + 1))
    assert ok is True, why


def test_lossy_below_floor_refused():
    pol = dict(repair.DEFAULTS)
    ok, why = repair.may_apply(pol, _best(True, pol["min_recovered_messages"] - 1))
    assert ok is False and "min_recovered_messages" in why


def test_lossy_refused_when_allow_lossy_false():
    pol = {"allow_lossy": False, "min_recovered_messages": 1}
    ok, why = repair.may_apply(pol, _best(True, 1000))
    assert ok is False and "allow_lossy" in why


def test_lossless_applies_even_under_floor():
    pol = {"allow_lossy": False, "min_recovered_messages": 10 ** 9}
    ok, _ = repair.may_apply(pol, _best(False, 1))
    assert ok is True


def test_unverified_never_applies():
    pol = dict(repair.DEFAULTS)
    assert repair.may_apply(pol, {"verified": False, "healthy": True,
                                  "loss_detected": False, "messages": 999})[0] is False


def test_guard_policy_file_has_loss_keys():
    import json
    cfg = json.loads((ROOT / "state" / "fleet" / "state_db_guard.json").read_text())
    assert cfg["allow_lossy"] is True
    assert isinstance(cfg["min_recovered_messages"], int)
    assert cfg["min_recovered_messages"] > 0
