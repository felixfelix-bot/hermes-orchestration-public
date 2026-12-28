#!/usr/bin/env python3
"""OpenRouter per-model rates are CONFIG-AS-CODE (pr/or-rates-cac).

Deterministic pricing for the OpenRouter lane: the rate table moves OUT of
the Python dict ``_OPENROUTER_MODEL_RATES`` (scripts/engine/zai_proxy.py) INTO
the versioned repo file ``state/fleet/or_model_rates.json``, deployed to the
bot dir (``~/.hermes/bot/or_model_rates.json``) by ansible role 29-live-router
and loaded at request time through a short-TTL cache — the exact pattern of
``or_upstream_order.json`` / ``_or_upstream_order_config()``.

Why: the F1 price audit (scripts/fleet/price_truth_audit.py) found 8
belief-vs-truth violations on the openrouter lane (2026-10-10 run) because
price updates required a Python edit + engine restart. Rates are DATA — a
snapshot of a vendor card — so they belong in a state file the operator can
update + redeploy WITHOUT touching the engine (see
DECISIONS.md "Catalogs vs choices": anything that is not a *choice* belongs in
``state/fleet/``).

Invariants asserted here:

  (a) the deployed JSON WINS over the hard-coded Python seed — the loader
      must return the file's rows, so a redeployed card takes effect within
      the TTL, no restart;
  (b) a missing/corrupt file falls back to the Python seed dict and never
      raises — the proxy keeps routing with the last-known-good numbers;
  (c) the cost-lookup path actually consults the JSON-backed table, not just
      the seed;
  (d) the F1 audit's default openrouter claim is the JSON file when it is
      present (repo copy, or the deployed bot copy the audit's repo-relative
      path resolution finds), so the audit and the engine can never disagree
      about which table is the claim;
  (e) the versioned artifact carries per-model truth-source metadata
      (upstream pinning) so a like-for-like comparison stays possible.

Run:
  /usr/bin/python3 -m pytest tests/test_or_model_rates.py -q
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "scripts" / "engine"
REPO_RATES = ROOT / "state" / "fleet" / "or_model_rates.json"
AUDIT = ROOT / "scripts" / "fleet" / "price_truth_audit.py"
CONFIG = ROOT / "state" / "fleet" / "vendor_truth_sources.json"

sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ENGINE / "src"))

spec = importlib.util.spec_from_file_location("zp", ENGINE / "zai_proxy.py")
zp = importlib.util.module_from_spec(spec)
sys.modules["zp"] = zp
spec.loader.exec_module(zp)

CANONICAL_OR_MODEL = "deepseek/deepseek-v4.1-flash"   # the slug OR serves
CANONICAL_MODEL_ID = "deepseek/deepseek-flash"        # the fleet canonical id

# The 3:1 input:output blend the engine applies (_BLENDED_RATIO_INPUT/OUTPUT).
def _blended(rates: dict) -> float:
    return rates["input"] * 0.75 + rates["output"] * 0.25


def _rates_json(models: dict) -> str:
    return json.dumps({"version": 1, "updated": "2026-10-12", "models": models})


@pytest.fixture(autouse=True)
def _audit_repo(monkeypatch):
    """Pin the audit's repo discovery to THIS checkout.

    ``price_truth_audit.find_repo()`` walks $TRUTH_AUDIT_REPO, then
    ~/hermes-orchestration, then the cwd; on a host where the primary clone is
    a DIFFERENT checkout (or absent) the claim would otherwise resolve to that
    tree's or_model_rates.json and the test would assert against the wrong
    file. Try the same env hook role 53 sets in the cron wrapper.
    """
    monkeypatch.setenv("TRUTH_AUDIT_REPO", str(ROOT))


@pytest.fixture()
def deployed_rates(monkeypatch, tmp_path):
    """Point the engine at a temp deployed copy of the rates file."""
    p = tmp_path / "or_model_rates.json"
    monkeypatch.setattr(zp, "_OR_MODEL_RATES_PATH", str(p))
    zp._or_model_rates_cache.update({"data": None, "ts": 0.0})
    return p


@pytest.fixture()
def no_rates(monkeypatch, tmp_path):
    """No deployed rates file at all (cold node / pre-deploy)."""
    monkeypatch.setattr(zp, "_OR_MODEL_RATES_PATH", str(tmp_path / "absent.json"))
    zp._or_model_rates_cache.update({"data": None, "ts": 0.0})


# ── (a) JSON wins over the Python seed ─────────────────────────────────────

def test_deployed_json_overrides_the_python_seed(deployed_rates):
    models = {CANONICAL_OR_MODEL: {"input": 9.99, "cached_input": 8.88,
                                   "output": 7.77}}
    deployed_rates.write_text(_rates_json(models))
    table = zp._or_model_rates_config()
    assert table["models"][CANONICAL_OR_MODEL]["input"] == pytest.approx(9.99)
    assert table["models"][CANONICAL_OR_MODEL]["output"] == pytest.approx(7.77)


def test_cost_lookup_uses_the_json_row_not_the_seed(deployed_rates):
    """A redeployed card takes effect on the cost path within the TTL."""
    models = {CANONICAL_OR_MODEL: {"input": 4.0, "cached_input": 2.0,
                                   "output": 8.0}}
    deployed_rates.write_text(_rates_json(models))
    cost = zp._get_provider_cost("openrouter", CANONICAL_MODEL_ID)
    assert cost == pytest.approx(
        (2.0 * 0.91 + 4.0 * 0.09) * 0.75 + 8.0 * 0.25, abs=1e-6)


def test_json_without_a_cached_tier_keeps_the_plain_blend(deployed_rates):
    """Compat: {input, output}-only rows keep the legacy 3:1 blend."""
    models = {"z-ai/glm-5.2": {"input": 1.0, "output": 3.0}}
    deployed_rates.write_text(_rates_json(models))
    assert zp._get_provider_cost("openrouter", "glm-5.2") == pytest.approx(
        1.0 * 0.75 + 3.0 * 0.25)


# ── (b) never crash: fall back to the Python seed ───────────────────────────

def test_missing_file_falls_back_to_the_seed_table(no_rates):
    table = zp._or_model_rates_config()
    assert table["models"]["z-ai/glm-5.2"]["input"] == pytest.approx(
        zp._OPENROUTER_MODEL_RATES["z-ai/glm-5.2"]["input"])


def test_missing_file_still_prices_the_pinned_lane(no_rates):
    """No file ⇒ the seed's cache-aware row still prices the lane."""
    cost = zp._get_provider_cost("openrouter", CANONICAL_MODEL_ID)
    assert cost == pytest.approx(
        (0.01 * 0.91 + 0.077 * 0.09) * 0.75 + 0.55 * 0.25, abs=1e-6)


def test_corrupt_file_falls_back_to_the_seed_table(monkeypatch, tmp_path):
    bad = tmp_path / "or_model_rates.json"
    bad.write_text("{not json")
    monkeypatch.setattr(zp, "_OR_MODEL_RATES_PATH", str(bad))
    zp._or_model_rates_cache.update({"data": None, "ts": 0.0})
    table = zp._or_model_rates_config()
    assert table["models"][CANONICAL_OR_MODEL]["input"] == pytest.approx(0.077)


def test_non_dict_file_falls_back_to_the_seed_table(monkeypatch, tmp_path):
    weird = tmp_path / "or_model_rates.json"
    weird.write_text("[1, 2, 3]")
    monkeypatch.setattr(zp, "_OR_MODEL_RATES_PATH", str(weird))
    zp._or_model_rates_cache.update({"data": None, "ts": 0.0})
    table = zp._or_model_rates_config()
    assert "models" in table and table["models"]


# ── (c) the TTL cache actually caches ─────────────────────────────────────

def test_ttl_cache_serves_within_the_window(monkeypatch, deployed_rates):
    """Within the TTL a re-read is NOT performed (cheap hot path)."""
    models = {"z-ai/glm-5.2": {"input": 1.0, "output": 3.0}}
    deployed_rates.write_text(_rates_json(models))
    first = zp._or_model_rates_config()
    # flip the file mid-TTL; the cache must keep serving the old card
    deployed_rates.write_text(_rates_json(
        {"z-ai/glm-5.2": {"input": 5.0, "output": 5.0}}))
    again = zp._or_model_rates_config()
    assert again["models"]["z-ai/glm-5.2"]["input"] == pytest.approx(1.0)
    # expire: the re-read picks up the flip
    monkeypatch.setattr(zp, "_or_model_rates_cache", {"data": first, "ts": 0.0})
    expired = zp._or_model_rates_config()
    assert expired["models"]["z-ai/glm-5.2"]["input"] == pytest.approx(5.0)


# ── (d) the F1 audit's default openrouter claim is the JSON ────────────────

def test_repo_rates_file_exists_and_carries_the_seed_rows():
    """The versioned artifact exists and seeds TODAY's dict rows verbatim."""
    data = json.loads(REPO_RATES.read_text())
    assert int(data["version"]) >= 1
    for mid, row in zp._OPENROUTER_MODEL_RATES.items():
        got = data["models"].get(mid)
        assert got is not None, f"or_model_rates.json is missing row {mid}"
        assert got["input"] == pytest.approx(row["input"]), mid
        assert got["output"] == pytest.approx(row["output"]), mid
        if "cached_input" in row:
            assert got["cached_input"] == pytest.approx(row["cached_input"]), mid


def test_repo_rates_file_carries_truth_source_metadata():
    """The pinned lane's row names its upstream + fetch date (like-for-like)."""
    data = json.loads(REPO_RATES.read_text())
    row = data["models"][CANONICAL_OR_MODEL]
    assert row["upstream"] == "InferenceNet"
    assert row["fetched"].startswith("2026")


def test_audit_loads_openrouter_claims_from_the_json_file(tmp_path):
    """load_claims prefers the JSON rates file over the ast-parsed dict.

    A JSON row that differs from the dict row must show through in the
    returned per_model claims — proving the audit audits the file that
    prices the lane, not the stale Python seed.
    """
    src = AUDIT.read_text()
    assert "or_model_rates.json" in src, (
        "the audit must name or_model_rates.json as the openrouter claim source")
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    import price_truth_audit as pta
    try:
        # a temp JSON whose glm row deliberately differs from the seed
        altered = json.loads(REPO_RATES.read_text())
        altered["models"]["z-ai/glm-5.2"]["input"] = 3.21
        alt_path = tmp_path / "or_model_rates.json"
        alt_path.write_text(json.dumps(altered))

        cfg = json.loads(CONFIG.read_text())
        claims = pta.load_claims(
            cfg, CONFIG, claim_file=None, as_of=None,
            or_rates_path=alt_path)
        row = claims["per_model"]["openrouter"]["z-ai/glm-5.2"]
        assert row["input"] == pytest.approx(3.21)
        # ...and the rows the file does not alter still come through
        assert claims["per_model"]["openrouter"]["moonshotai/kimi-k3"][
            "input"] == pytest.approx(0.73)
    finally:
        sys.path.remove(str(ROOT / "scripts" / "fleet"))
        sys.modules.pop("price_truth_audit", None)


def test_audit_defaults_to_the_repo_rates_file():
    """No explicit path ⇒ the repo's state/fleet copy is the claim."""
    sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
    import price_truth_audit as pta
    try:
        cfg = json.loads(CONFIG.read_text())
        claims = pta.load_claims(cfg, CONFIG, claim_file=None, as_of=None)
        or_rows = claims["per_model"]["openrouter"]
        repo = json.loads(REPO_RATES.read_text())["models"]
        for mid in repo:
            assert or_rows[mid]["input"] == pytest.approx(
                repo[mid]["input"]), mid
    finally:
        sys.path.remove(str(ROOT / "scripts" / "fleet"))
        sys.modules.pop("price_truth_audit", None)


# ── (e) deployed copy of the artifact + deploy wiring ──────────────────────

def test_role29_copies_the_rates_json():
    """The ansible role must deploy the new file (role 29 owns the bot dir)."""
    tasks = (ROOT / "roles" / "29-live-router" / "tasks" / "main.yml").read_text()
    assert "or_model_rates.json" in tasks, (
        "role 29-live-router must copy state/fleet/or_model_rates.json to the "
        "bot dir, mirroring the or_upstream_order.json task")


def test_repo_json_matches_the_deployed_live_copy_when_present():
    """Parity: when a live bot copy exists it must equal the repo file.

    Skipped silently when the live copy is absent (hermetic CI / cold node)
    — role 29 deploys on the router host, not necessarily here.
    """
    live = Path.home() / ".hermes" / "bot" / "or_model_rates.json"
    if not live.is_file():
        pytest.skip("no deployed copy on this host")
    assert json.loads(live.read_text()) == json.loads(REPO_RATES.read_text()), (
        "deployed or_model_rates.json drifted from the repo copy")