#!/usr/bin/env python3
"""RED-first contract: tencent/hy4-preview is a live reviewer on OpenRouter.

2026-10-15 (operator decision): restore the fleet's cheapest known-good
cross-family reviewer by re-enabling `tencent/hy4-preview` on the OpenRouter
lane. It was orphaned when OpenRouter + DeepInfra were both scoped to the
DeepSeek family (2026-10-12/14); the z.ai `ours` lane that normally carries the
$0 default reviewer (glm-5.3) is weekly-exhausted, so no cross-family reviewer
was dispatchable at all.

DeepInfra STAYS DeepSeek-V4.1-Flash-only (it server-side substitutes any other
model — a model-identity violation), so OpenRouter is the sole carrier.

Loads the REPO engine copy (the source of truth), like
tests/test_review_router_floor.py.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"

HY4 = "tencent/hy4-preview"
FLASH = "deepseek/deepseek-flash"
ALIAS = "hermes/workhorse"


def _load(name: str, filename: str):
    # ENGINE must be importable: zai_proxy does `import router_state`, a sibling
    # module in scripts/engine.
    sys.path.insert(0, str(ENGINE))
    spec = importlib.util.spec_from_file_location(name, ENGINE / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        spec.loader.exec_module(mod)
    return mod


def _router():
    # zai_proxy first so flat_router's own `import zai_proxy` binds the repo copy.
    _load("zai_proxy", "zai_proxy.py")
    sys.modules.pop("flat_router", None)
    return _load("flat_router", "flat_router.py")


def test_hy4_is_registered_on_openrouter_only():
    fr = _router()
    lanes = {name for name, models in fr.PROVIDER_MODELS.items() if HY4 in models}
    assert lanes == {"openrouter"}, (
        f"tencent/hy4-preview must be carried by openrouter ONLY (per the "
        f"DeepInfra flash-only directive); carriers={sorted(lanes)}")


def test_deepinfra_stays_flash_only():
    fr = _router()
    assert fr.PROVIDER_MODELS["deepinfra"] == {FLASH, ALIAS}, (
        "deepinfra must stay DeepSeek-V4.1-Flash-only (server-side substitution); "
        "hermes/workhorse is the same Flash identity, not a second model")


def test_hy4_is_a_review_candidate_on_openrouter():
    fr = _router()
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        cands = fr.select_provider(HY4, task_type="review")
    by_name = {c.name: c for c in cands}
    assert "openrouter" in by_name, sorted(by_name)
    assert by_name["openrouter"].model == HY4, by_name["openrouter"].model
    # a real reviewer candidate costs something finite (not the +inf fallback)
    assert by_name["openrouter"].effective_cost != float("inf")


def test_openrouter_dispatch_translation_present():
    zp = _load("zai_proxy", "zai_proxy.py")
    mapping = zp._PROVIDER_MODEL_NAMES["openrouter"]
    assert mapping.get(HY4) == HY4, (
        "openrouter must carry a dispatch translation for tencent/hy4-preview "
        "(a registered model with no translation is the 'every dispatch fails' trap)")


def test_openrouter_candidate_set_is_deepseek_plus_hy4_plus_workhorse():
    fr = _router()
    # 2026-12-24: reconciled with the Kev lineage allowlist (Kimi K3.1 + GLM
    # 5.3/5.3-flash added; deepseek-v4-pro removed from the OpenRouter lane).
    assert fr.PROVIDER_MODELS["openrouter"] == {
        FLASH, ALIAS, HY4, "kimi-k3.1", "glm-5.3", "glm-5.3-flash"}, sorted(
        fr.PROVIDER_MODELS["openrouter"])


if __name__ == "__main__":
    test_hy4_is_registered_on_openrouter_only()
    test_deepinfra_stays_flash_only()
    test_hy4_is_a_review_candidate_on_openrouter()
    test_openrouter_dispatch_translation_present()
    test_openrouter_candidate_set_is_deepseek_plus_hy4_plus_workhorse()
    print("hy4 openrouter lane: OK")
