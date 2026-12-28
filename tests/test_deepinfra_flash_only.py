#!/usr/bin/env python3
"""deepinfra is a DeepSeek **V4.1-Flash-only** lane + the substitution signal.

Operator directive 2026-10-14 (verbatim): "the deepinfra was configured to
function this way server side … mark the deepinfra lane as deepseek-v4.1 flash
only" and "yes please do that" to the model-substitution signal.

deepinfra is server-side configured to serve ONLY ``deepseek-ai/DeepSeek-V4.1-Flash``
(substituting any other requested model). These tests pin the end state:

  (a) ``flat_router.PROVIDER_MODELS["deepinfra"]`` == ``{deepseek/deepseek-flash}``
      — ``deepseek/deepseek-v4-pro`` removed so a pro request can never be
      dispatched to deepinfra and returned as Flash;
  (b) ``zai_proxy._PROVIDER_MODEL_NAMES["deepinfra"]`` maps flash -> V4.1-Flash
      only (no stale pro/glm/hy4 translations);
  (c) the derived ``state/fleet/lane_model_coverage.json`` agrees;
  (d) ``_subst_header()`` emits ``X-Model-Substituted`` ONLY when the model
      actually changed (the D-138 / tier-fallback observability signal).

Loads engine modules by PATH under private names (order-independent), mirroring
tests/test_router_integrity_phase4.py.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENG = ROOT / "scripts" / "engine"

FLASH = "deepseek/deepseek-flash"
PRO = "deepseek/deepseek-v4-pro"
FLASH_NATIVE = "deepseek-ai/DeepSeek-V4.1-Flash"
ALIAS = "hermes/workhorse"


def _load_cached(mod_name: str, path: Path):
    if str(ENG) not in sys.path:
        sys.path.insert(0, str(ENG))
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _flat_router():
    return _load_cached("flat_router_deepinfra_test", ENG / "flat_router.py")


def _zai_proxy():
    return _load_cached("zp_deepinfra_test", ENG / "zai_proxy.py")


# --------------------------- (a) candidacy gate ----------------------------
def test_deepinfra_registry_is_flash_only():
    fr = _flat_router()
    assert fr.PROVIDER_MODELS["deepinfra"] == {FLASH, ALIAS}, (
        "deepinfra must register ONLY the DeepSeek-V4.1-Flash family; a pro "
        "entry lets a pro request be served Flash by deepinfra. hermes/workhorse "
        "is the same Flash identity, not a second model."
    )


def test_pro_is_not_lost_and_not_on_deepinfra():
    fr = _flat_router()
    lanes = [name for name, ms in fr.PROVIDER_MODELS.items() if PRO in ms]
    assert lanes, "removing deepinfra must not orphan deepseek/deepseek-v4-pro"
    assert "deepinfra" not in lanes


# --------------------------- (b) dispatch map ------------------------------
def test_deepinfra_dispatch_map_is_flash_only():
    zp = _zai_proxy()
    assert zp._PROVIDER_MODEL_NAMES["deepinfra"] == {
        FLASH: FLASH_NATIVE, ALIAS: FLASH_NATIVE}


def test_deepinfra_dispatch_map_has_no_stale_glm_or_pro():
    zp = _zai_proxy()
    m = zp._PROVIDER_MODEL_NAMES["deepinfra"]
    for stale in (PRO, "glm-5.2", "glm-5.3", "tencent/hy4-preview"):
        assert stale not in m, f"stale deepinfra translation still present: {stale}"


# --------------------------- (c) derived coverage --------------------------
def test_lane_model_coverage_agrees():
    doc = json.loads(
        (ROOT / "state" / "fleet" / "lane_model_coverage.json").read_text())
    assert doc["lanes"]["deepinfra"]["models"] == [FLASH]


# --------------------------- (d) substitution signal -----------------------
def test_subst_header_only_on_change():
    zp = _zai_proxy()
    assert zp._subst_header("glm-5.3", FLASH) == [
        ("X-Model-Substituted", f"glm-5.3 -> {FLASH}")]
    assert zp._subst_header("glm-5.3", "glm-5.3") == []
    assert zp._subst_header(None, FLASH) == []
    assert zp._subst_header("glm-5.3", None) == []
    assert zp._subst_header("", "") == []
