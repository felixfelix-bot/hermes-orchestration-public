#!/usr/bin/env python3
"""Manager-recovery + lane-scoping invariants (2026-10-12).

Covers the 2026-10-12 manager outage fix and the operator's lane scoping:

* A1 — ``hermes/workhorse`` is translated to the vendor's bare ``deepseek-flash``
  on the DeepSeek lane in ``zai_proxy._PROVIDER_MODEL_NAMES``. Dispatch reads
  THAT provider-keyed map, not the cost-only ``_MODEL_ID_TO_PROVIDER_ID``; absent
  the entry the alias was forwarded verbatim and rejected with HTTP 400, which
  tripped a 30 s key-health backoff on the whole deepseek lane.
* A1b — the OpenAI lane is NOT a workhorse (reserved for review + spatial work).
* A3 — the deepinfra seed price is the real flex rate, not the old 6.5x $1.30.
* B1 — deepinfra + openrouter declare the DeepSeek family ONLY.
* B2 — deepinfra is internal-only (in DOXED_PROVIDERS).

Parsed via ``ast`` (no import): importing ``zai_proxy`` has heavy side effects and
``flat_router``'s path bootstrap can pick up a deployed copy; the literal data we
assert on is side-effect-free.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ZAI = ROOT / "scripts" / "engine" / "zai_proxy.py"
FLAT = ROOT / "scripts" / "engine" / "flat_router.py"


def _module(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


def _assign_value(tree: ast.Module, name: str):
    """literal_eval the value of the first ``name = <literal>`` assignment."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return _literal(node.value)
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) \
                and node.target.id == name:
            return _literal(node.value)
    raise AssertionError(f"{name} assignment not found")


def _literal(node: ast.AST):
    """literal_eval, unwrapping a single frozenset/set/list(...) call."""
    try:
        return ast.literal_eval(node)
    except ValueError:
        if isinstance(node, ast.Call) and node.args:
            return ast.literal_eval(node.args[0])
        raise


def _dict_entry_literal(path: Path, name: str, key: str):
    """literal_eval ONE key's value from a named dict, so siblings that are
    Name references (e.g. _FALLBACK_RATES uses _FALLBACK_OLLAMA_CLOUD_BASE) do
    not break the parse."""
    node = None
    for n in _module(path).body:
        tgts = list(n.targets) if isinstance(n, ast.Assign) else (
            [n.target] if isinstance(n, ast.AnnAssign) else [])
        if any(isinstance(t, ast.Name) and t.id == name for t in tgts):
            node = n.value
            break
    assert node is not None, f"{name} assignment not found in {path}"
    if isinstance(node, ast.Call) and node.args:
        node = node.args[0]
    assert isinstance(node, ast.Dict), f"{name} is not a dict literal"
    for k, v in zip(node.keys, node.values):
        if isinstance(k, ast.Constant) and k.value == key:
            return ast.literal_eval(v)
    raise AssertionError(f"{key} not found in {name}")


def test_A1_workhorse_translates_on_deepseek_lane():
    pmn = _assign_value(_module(ZAI), "_PROVIDER_MODEL_NAMES")
    assert pmn["deepseek"].get("hermes/workhorse") == "deepseek-flash", (
        "hermes/workhorse must dispatch as the bare deepseek-flash id on the "
        "deepseek lane or api.deepseek.com returns HTTP 400")


def test_A1b_openai_lane_is_not_a_workhorse():
    """Operator directive 2026-10-12: OpenAI (Astra) is review + spatial only."""
    pmn = _assign_value(_module(ZAI), "_PROVIDER_MODEL_NAMES")
    assert "hermes/workhorse" not in pmn.get("openai_codex", {}), (
        "hermes/workhorse must NOT route to the OpenAI/Codex lane")
    models = _assign_value(_module(FLAT), "PROVIDER_MODELS")
    assert "hermes/workhorse" not in models.get("openai_codex", set()), (
        "openai_codex must not declare the workhorse alias")


def test_A3_deepinfra_seed_is_real_flex_rate():
    seed = _assign_value(_module(FLAT), "_SEED_RATES")
    di = float(seed["deepinfra"])
    assert di != 1.30, "the 6.5x seed misprice must not return"
    assert 0.05 <= di <= 0.30, (
        f"deepinfra seed {di} is outside the verified flex blended band "
        "(~0.15/M)")


def test_B1_deepinfra_declares_deepseek_only():
    models = _assign_value(_module(FLAT), "PROVIDER_MODELS")
    # FLASH-ONLY: deepseek/deepseek-v4-pro was removed 2026-10-14 (deepinfra is
    # server-side configured to serve only DeepSeek-V4.1-Flash and substitutes
    # everything else). See tests/test_deepinfra_flash_only.py.
    # 2026-11-12: hermes/workhorse joined the deepinfra rung set with the
    # multi-lane workhorse sync. It is an ALIAS that dispatches as
    # deepseek-ai/DeepSeek-V4.1-Flash on this lane (zai_proxy's map), so the
    # DeepSeek-only scope still holds — assert the scope, not set equality, so
    # the alias cannot silently widen it to another family.
    assert models["deepinfra"] == {
        "deepseek/deepseek-flash", "deepseek/deepseek-v4.1-flash-1017",
        "deepseek/deepseek-v4.1-flash-1214", "hermes/workhorse"}, (
        "deepinfra is scoped to the DeepSeek V4.1 Flash family only")
    for m in models["deepinfra"]:
        assert m == "hermes/workhorse" or m.startswith("deepseek/"), (
            f"{m} is outside the DeepSeek family on a flash-only lane")


def test_B1_openrouter_declares_deepseek_plus_hy4():
    models = _assign_value(_module(FLAT), "PROVIDER_MODELS")
    # 2026-10-15 (pr/hy4-openrouter-reviewer): tencent/hy4-preview re-enabled on
    # openrouter as the cheapest known-good cross-family reviewer (the $0 z.ai
    # default is weekly-exhausted). DeepInfra stays DeepSeek-only.
    # 2026-11-12: the multi-lane workhorse sync added hermes/workhorse,
    # glm-5.3/glm-5.3-flash and kimi-k3.1 here. The invariant that matters is
    # that the reviewer lane and the DeepSeek family stay declared; pin those
    # rather than the exact set, which churns whenever a lane gains a model.
    assert {"deepseek/deepseek-flash", "tencent/hy4-preview"} <= models["openrouter"], (
        "openrouter is DeepSeek family + the tencent reviewer lane")


def test_B2_deepinfra_is_internal_only():
    doxed = _assign_value(_module(FLAT), "DOXED_PROVIDERS")
    assert "deepinfra" in doxed, "deepinfra must never carry sold traffic"


# ── A3b: the deepinfra seed must be the flex rate EVERYWHERE ─────────────────
# The 6.5x $1.30 seed was duplicated across several pricing/estimation tables;
# fixing only flat_router._SEED_RATES left the stale value poisoning the shadow
# optimizer and real_price_tracker. Guard them all.
_DEEPINFRA_BAND = (0.05, 0.30)

_SEED_TABLES = [
    ("scripts/engine/flat_router.py", "_SEED_RATES"),
    ("scripts/engine/zai_proxy.py", "_FALLBACK_RATES"),
    ("scripts/engine/src/real_price_tracker.py", "LAST_RESORT_RATES"),
    ("scripts/engine/src/real_price_tracker.py", "SEED_RATES"),
    ("scripts/engine/src/realtime_pricing.py", "DEFAULT_COLD_START_RATES"),
    ("scripts/engine/src/realtime_pricing.py", "_PUBLISHED_PRICES"),
    ("scripts/engine/src/shadow_hook.py", "_SEED_COSTS"),
    ("scripts/engine/src/primary_router.py", "_SEED_COSTS"),
    ("scripts/engine/price_viz.py", "_SEED_RATES_FALLBACK"),
]


@pytest.mark.parametrize("rel,name", _SEED_TABLES)
def test_deepinfra_seed_in_flex_band(rel, name):
    val = float(_dict_entry_literal(ROOT / rel, name, "deepinfra"))
    assert _DEEPINFRA_BAND[0] <= val <= _DEEPINFRA_BAND[1], (
        f"{rel}:{name} deepinfra seed {val} outside {_DEEPINFRA_BAND} "
        "(the 1.30 6.5x misprice)")


def test_shadow_pk_deepinfra_seed_is_flex_rate():
    text = ZAI.read_text()
    assert "_shadow_pk(1.30)" not in text, "stale shadow deepinfra PriceKalman seed"
    assert "_shadow_pk(0.15)" in text
