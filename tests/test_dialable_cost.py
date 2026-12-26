#!/usr/bin/env python3
"""§32.11/D-138: lanes priced to +inf must be SKIPPED, not dialed.

An unfunded lane (deepinfra/openrouter return 402 on inference while their
/models probe stays healthy) sorts last but must not be tried; otherwise the
router burns the request cycling unfunded lanes and can 503.

Run:
  /usr/bin/python3 -m pytest tests/test_dialable_cost.py -q
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

spec = importlib.util.spec_from_file_location("zp", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zp)


def test_inf_is_not_dialable():
    assert zp._dialable_cost(float("inf")) is False
    assert zp._dialable_cost(float("-inf")) is False


def test_finite_costs_are_dialable():
    assert zp._dialable_cost(0.0) is True
    assert zp._dialable_cost(0.5) is True
    assert zp._dialable_cost(1e9) is True


def test_bad_cost_is_optimistic():
    assert zp._dialable_cost(None) is True
    assert zp._dialable_cost("nonsense") is True


def test_flat_loop_skips_inf():
    src = (ENGINE / "zai_proxy.py").read_text()
    assert "_dialable_cost(cost)" in src
    # the guard must guard the dial loop, not merely exist
    assert "if not _dialable_cost(cost):" in src
