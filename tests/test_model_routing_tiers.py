"""Model routing is tier-based, not a concrete pin (Signal outage 2026-10-09)."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_manager_delta_uses_manager_tier():
    d = yaml.safe_load((ROOT / "config/desired/profiles/manager.delta.yaml").read_text())
    assert str(d["model"]["default"]).startswith("tier/"), d["model"]["default"]
    assert d["model"]["default"] == "tier/fleet-3"


def test_role29_applies_tier_aliases():
    s = (ROOT / "roles/29-live-router/tasks/main.yml").read_text()
    assert "router_model_manager_tier" in s
    assert "router_model_global_tier" in s
    # the concrete-pin invocation must be gone
    assert "--model {{ router_model_deepseek_flash_canonical }}" not in s


def test_manager_tier_is_defined():
    t = yaml.safe_load((ROOT / "state/fleet/model_tiers.yaml").read_text())
    tiers = t.get("tiers", {})
    assert "tier/fleet-3" in tiers
    spec = tiers["tier/fleet-3"]
    # the manager minimum benchmark floor the router enforces
    assert spec.get("min_coding_class") == "pro"
    assert spec.get("min_tool_use") == "strong"
    assert spec.get("fallback_policy") == "fail_closed"
    # legacy name remains a deprecated compatibility alias of the same floor
    legacy = tiers["tier/manager-min"]
    assert legacy.get("deprecated") is True
    assert legacy.get("alias_of") == "tier/fleet-3"
    for key in ("resolution", "min_context", "min_coding_class",
                "min_tool_use", "max_empty_rate", "min_reasoning",
                "fallback_policy", "candidates", "fallback_model"):
        assert legacy[key] == spec[key], key


def test_openbao_dropins_use_valid_systemd_comment():
    for rel in ("systemd/hermes-gateway.service.d/openbao-keys.conf",
                "systemd/zai-proxy.service.d/openbao-keys.conf"):
        first = (ROOT / rel).read_text().splitlines()[0]
        assert not first.lstrip().startswith("//"), f"{rel}: {first!r}"
        assert first.lstrip().startswith("#"), f"{rel}: {first!r}"
