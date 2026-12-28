#!/usr/bin/env python3
"""Operator retirement preserves the working primary Ollama lane only."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "scripts" / "engine"


def _load(name: str, filename: str):
    sys.path.insert(0, str(ENGINE))
    spec = importlib.util.spec_from_file_location(name, ENGINE / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_retired_free_plan_lanes_are_not_routable():
    fr = _load("flat_router_retirement_test", "flat_router.py")
    assert fr.PROVIDER_MODELS["ollama_cloud_2"] == set()
    assert fr.PROVIDER_MODELS["ollama_cloud_4"] == set()
    assert fr.PROVIDER_MODELS["ollama_cloud"]


def test_only_primary_ollama_key_is_in_dispatch_rotation():
    zp = _load("zai_proxy_retirement_test", "zai_proxy.py")
    assert [name for name, _ in zp._OLLAMA_CLOUD_KEYS] == ["ollama_cloud"] or not zp._OLLAMA_CLOUD_KEYS
