#!/usr/bin/env python3
"""Tests for exhaustion-gate.py sell-side pool selection.

The `ours` z.ai key is our INTERNAL key. It must never be priced/sold on the
routstr sell-side: doing so subjects it to the 60% weekly-cap delist, which
marked the only working z.ai key as unavailable (2026-09-21 incident).

Standalone:  python3 scripts/engine/test_exhaustion_gate.py
pytest:      python3 -m pytest scripts/engine/test_exhaustion_gate.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "exhaustion_gate", HERE / "src" / "exhaustion-gate.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


eg = _load()


def test_ours_not_sold_on_routstr():
    pools = eg._pools_to_sell()
    assert "ours" not in pools, "ours is internal — must not be routstr sell-side"
    assert "ollama_cloud" in pools
    assert "ollama_cloud_2" in pools


if __name__ == "__main__":
    test_ours_not_sold_on_routstr()
    print("PASS test_ours_not_sold_on_routstr")
