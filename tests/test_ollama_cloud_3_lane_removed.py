#!/usr/bin/env python3
"""Removed lane: ``ollama_cloud_3`` must be gone from EVERY registry (2026-10-04).

Operator decision (Felix, 2026-10-04): *"please remove ollama_cloud_3 from the
router. I don't intend to renew it."* The third Ollama Cloud subscription was
answering **403 subscription payment past due**; the operator will not renew, so
the lane is REMOVED — not merely benched.

A ``.key_disabled_<lane>`` flag only filters at health time: the lane stays a
registered candidate and any future ``PROVIDER_MODELS``-driven path can re-admit
it. A flag and a removal read identically on a board and differ completely in the
engine, so this suite pins the STRUCTURAL removal:

  * every in-process registry (models, seed rate, tier, flat-rate set, doxed
    set, dispatch arm, native-name translation map, key/fallback/paywall maps);
  * the engine + ops source files that declare the lane — a leftover literal in
    ANY of them is a re-admission site (comments included: a stale comment is
    how the next reader learns the lane exists);
  * the derived/curated config it was named in.

The sibling Ollama lanes (``ollama_cloud``, ``_2``, ``_4``) must be untouched —
pinned at the bottom, so this suite cannot pass by deleting too much.

Run: /home/fleet/.hermes/hermes-agent/venv/bin/python -m pytest \\
        tests/test_ollama_cloud_3_lane_removed.py -q
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"

REMOVED = "ollama_cloud_3"
SURVIVORS = ("ollama_cloud", "ollama_cloud_2", "ollama_cloud_4")

# Load BOTH engine modules from THIS repo explicitly and register them under
# their canonical names (flat_router puts ~/.hermes/bot ahead of its own
# directory on sys.path and resolves zai_proxy lazily, so a plain `import` picks
# up the DEPLOYED copies and masks the repo change under test).
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ENGINE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


zp = _load("zai_proxy")
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))
fr = _load("flat_router")


# ── 1. flat_router registries ────────────────────────────────────────────────
def test_flat_router_registries_have_no_removed_lane():
    assert REMOVED not in fr.PROVIDER_MODELS, "still a routing candidate"
    assert REMOVED not in fr._SEED_RATES, "still seeded a price"
    assert REMOVED not in fr.PROVIDER_TIER, "still classified"
    assert REMOVED not in fr._FLAT_RATE_PROVIDERS, "still in the flat-rate set"
    assert REMOVED not in fr.DOXED_PROVIDERS, "still in the sold-lane filter"


def test_flat_router_has_no_ollama_dispatch_arm_for_the_removed_lane():
    """A candidate with no arm is worse than absent — assert the arm is gone.

    ``_make_dispatch_fn`` falls back to ``_dispatch_external`` for unknown
    names, so the assertion is about WHICH arm, not about None.
    """
    fn = fr._make_dispatch_fn(REMOVED)
    assert getattr(fn, "__name__", None) != "_dispatch_ollama", (
        "the removed lane still has the ollama dispatch arm"
    )


# ── 2. zai_proxy registries + credential plumbing ────────────────────────────
def test_zai_proxy_registries_have_no_removed_lane():
    assert REMOVED not in zp._PROVIDER_MODEL_NAMES, "still translates native ids"
    assert REMOVED not in zp._KEY_COST_MULTIPLIER, "still priced a cost multiplier"
    assert REMOVED not in zp._KEYED_LANES, "still a keyed lane"
    assert REMOVED not in zp._FALLBACK_RATES, "still has a fallback rate"
    assert REMOVED not in zp._OLLAMA_PAYWALL_FLAGS, "still has a paywall flag path"


def test_zai_proxy_credential_plumbing_removed():
    """The lane's key loader goes with the lane (no dead credential loading)."""
    assert not hasattr(zp, "OLLAMA_CLOUD_KEY_3"), (
        "OLLAMA_CLOUD_KEY_3 is still defined"
    )
    assert all(name != REMOVED for name, _key in zp._OLLAMA_CLOUD_KEYS), (
        "the ollama-any dispatcher still iterates the removed lane"
    )
    assert REMOVED not in zp._EXTERNAL_KEYS, "the removed key is still loaded"


# ── 3. source files: no literal anywhere (comments included) ─────────────────
SOURCE_FILES = (
    "scripts/engine/flat_router.py",
    "scripts/engine/zai_proxy.py",
    "scripts/engine/lane_wiring_audit.py",
    "scripts/engine/verify_fra_glm53_failover.py",
    "scripts/engine/src/real_price_tracker.py",
    "scripts/engine/src/catalog_drift_check.py",
    "scripts/engine/src/ollama_quota_tracker.py",
    "scripts/engine/src/ollama_extra_usage.py",
    "scripts/fleet/provider_probe.py",
    "scripts/fleet/proxy_watchdog.sh",
    "scripts/governance/derive_lane_model_coverage.py",
    "scripts/governance/price_allocation_proof.py",
)


@pytest.mark.parametrize("rel", SOURCE_FILES)
def test_engine_source_never_names_the_removed_lane(rel):
    p = ROOT / rel
    assert p.exists(), f"{rel} is missing — the inventory went stale"
    text = p.read_text()
    offenders = [i + 1 for i, line in enumerate(text.splitlines())
                 if REMOVED in line]
    assert not offenders, (
        f"{rel} still names the removed lane on line(s) {offenders} — every "
        f"occurrence is a potential re-admission site"
    )


# ── 4. runtime shape: the observability/ordering surfaces it fed ────────────
def test_runtime_snapshots_do_not_carry_the_removed_lane(monkeypatch):
    """Registry-level absence is not enough on its own.

    ``_snapshot_quota`` / ``_snapshot_health`` build the /quota and /health
    payloads and ``_ollama_cloud_key_order`` orders the ollama-any dispatcher's
    key list. Each of the three named the lane literally, so each could put a
    removed lane back in front of an operator (or a dispatcher) even with the
    registries clean. The quota lookup is canned here so the assertion is about
    the SHAPE, with no network/DB fetch.
    """
    canned = {"regime": "included", "session_used_pct": 0.0, "weekly_used_pct": 0.0,
              "monthly_used_pct": 0.0, "session_tokens": 0, "weekly_tokens": 0,
              "monthly_tokens": 0, "probe_exhausted": False,
              "server_used_pct": None, "probe_ts": None}
    monkeypatch.setattr(zp, "_get_ollama_quota_status", lambda *a, **k: dict(canned))
    monkeypatch.setattr(zp, "_is_key_healthy", lambda *a, **k: True)

    assert REMOVED not in zp._snapshot_quota(), "removed lane still in /quota"
    assert REMOVED not in zp._snapshot_health(), "removed lane still in /health"
    order = [name for name, _key in zp._ollama_cloud_key_order()]
    assert REMOVED not in order, "removed lane still ordered for dispatch"


def test_removed_key_env_is_not_consulted(monkeypatch):
    """Nothing may still read the removed lane's credential env var name.

    The env var is still present in the shared OpenBao/env file (an operator
    secret, not ours to delete here), so the gate under test is the loader map:
    with the lane's entry gone from ``_load_external_keys``, a key sitting in
    the environment must not resurrect the lane.
    """
    monkeypatch.setenv("OLLAMA_CLOUD_API_KEY_3_STOIC_HERSCHEL_499", "still-in-env")
    assert REMOVED not in zp._load_external_keys(), (
        "the removed lane's key var is still mapped back into the lane table"
    )


# ── 5. derived + curated config ─────────────────────────────────────────────
@pytest.mark.parametrize("rel", (
    "state/fleet/lane_capacity.json",
    "state/fleet/lane_model_coverage.json",
))
def test_derived_config_never_names_the_removed_lane(rel):
    p = ROOT / rel
    assert p.exists(), f"{rel} is missing"
    assert REMOVED not in p.read_text(), (
        f"{rel} still carries the removed lane (regenerate, do not hand-patch "
        f"a derived file into agreement)"
    )


# ── 6. the removal must not take its siblings with it ───────────────────────
@pytest.mark.parametrize("lane", SURVIVORS)
def test_sibling_ollama_lanes_are_untouched(lane):
    assert lane in fr.PROVIDER_MODELS
    assert lane in fr._SEED_RATES
    assert fr.PROVIDER_TIER.get(lane) == "included"
    assert lane in fr._FLAT_RATE_PROVIDERS
    assert lane in zp._PROVIDER_MODEL_NAMES
    assert getattr(fr._make_dispatch_fn(lane), "__name__", None) == "_dispatch_ollama"
    assert any(name == lane for name, _key in zp._OLLAMA_CLOUD_KEYS), (
        f"{lane} dropped from the _OLLAMA_CLOUD_KEYS registration list"
    )


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
