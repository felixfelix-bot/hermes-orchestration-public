#!/usr/bin/env python3
"""tests/test_delegation_single_source.py — ONE canonical delegation IaC source.

Context (2026-09-30): two delegation config-as-code mechanisms landed on master
the same day —

  * ``state/fleet/delegation_policy.json`` (primary pin only) applied by
    ``scripts/fleet/router_config_apply.py --delegation-policy`` from
    ``roles/29-live-router``; and
  * ``state/fleet/delegation_lane_resilience.json`` (primary + cross-family
    fallback chain) applied by ``scripts/fleet/delegation_lane_resilience.py``
    from ``roles/15-quality-gates``.

Two sources of truth for the same three keys (delegation.model/provider/
base_url) is how drift starts. This guard asserts the COLLAPSE holds and cannot
silently regress: exactly ONE policy file, ONE applier, ONE role call site, and
the redundant ``--delegation-policy`` path gone for good.

Red-first: this test FAILS while the two files/mechanisms coexist, then passes
after the collapse.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FLEET = REPO / "state" / "fleet"
ROLES = REPO / "roles"


# --------------------------------------------------------------------------- #
# 1. exactly ONE policy file under state/fleet/ and it is delegation_policy.json
# --------------------------------------------------------------------------- #
def test_exactly_one_delegation_policy_file():
    candidates = sorted(
        p.name for p in FLEET.iterdir()
        if p.is_file()
        and (p.name.startswith("delegation_policy")
             or ("delegation" in p.name and "lane" in p.name))
    )
    assert candidates == ["delegation_policy.json"], (
        "expected exactly one delegation policy file "
        "(state/fleet/delegation_policy.json); found: " + ", ".join(candidates)
    )


# --------------------------------------------------------------------------- #
# 2. the canonical file carries a primary AND a cross-family fallback chain
# --------------------------------------------------------------------------- #
def test_policy_is_market_routed():
    """2026-10-11: the delegation lane is market-routed — a tier alias and NO
    static fallback chain (the chain duplicated and fought the market router)."""
    pol = json.loads((FLEET / "delegation_policy.json").read_text())
    mgr = pol["profiles"]["manager"]
    primary = mgr["primary"]
    assert primary["model"] == "tier/delegation", primary
    assert primary["provider"] == "zai", primary
    assert mgr.get("market_routed") is True, "policy must declare market_routed"
    assert not (mgr.get("fallback_providers") or []), (
        "market-routed delegation must carry NO static fallback chain")
    # cross-family moved to the review verdict path
    assert pol["family_guard"]["where_enforced"].startswith(
        "scripts/fleet/reviewer_assign.py")


# --------------------------------------------------------------------------- #
# 3. the canonical applier's POLICY_NAME resolves to a file that exists
#    (parse the constant from the module — do not hard-code the string twice)
# --------------------------------------------------------------------------- #
def test_applier_policy_name_resolves():
    applier = REPO / "scripts" / "fleet" / "delegation_lane_resilience.py"
    text = applier.read_text()
    m = re.search(r'^POLICY_NAME\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    assert m, "POLICY_NAME constant not found in the canonical applier"
    name = m.group(1)
    assert (FLEET / name).is_file(), (
        f"the applier's POLICY_NAME ({name}) does not resolve to an existing "
        f"file under state/fleet/")
    assert name == "delegation_policy.json", (
        f"POLICY_NAME must point at the canonical policy (delegation_policy.json)"
        f"; got {name}")


# --------------------------------------------------------------------------- #
# 4. exactly ONE role file invokes the delegation-policy applier
# --------------------------------------------------------------------------- #
def test_exactly_one_role_call_site():
    callers = []
    for yml in ROLES.rglob("main.yml"):
        rel = yml.relative_to(REPO)
        txt = yml.read_text(errors="replace")
        if "delegation_lane_resilience.py" in txt:
            callers.append(str(rel))
    assert len(callers) == 1, (
        "expected exactly ONE role converging the delegation policy; found "
        + ", ".join(callers) if callers else "NONE")
    assert callers[0] == "roles/15-quality-gates/tasks/main.yml", (
        f"the single call site must be role 15 (no zai-proxy restart); "
        f"found {callers[0]}")


# --------------------------------------------------------------------------- #
# 5. router_config_apply.py no longer exposes --delegation-policy
# --------------------------------------------------------------------------- #
def test_router_config_apply_has_no_delegation_policy_arg():
    rca = REPO / "scripts" / "fleet" / "router_config_apply.py"
    text = rca.read_text()
    assert "--delegation-policy" not in text, (
        "router_config_apply.py must not expose --delegation-policy "
        "(the redundant applier path was removed)")
    assert "apply_delegation" not in text, (
        "router_config_apply.py must not define apply_delegation() "
        "(the redundant applier path was removed)")


if __name__ == "__main__":
    rc = 0
    for fn in (
        test_exactly_one_delegation_policy_file,
        test_policy_is_market_routed,
        test_applier_policy_name_resolves,
        test_exactly_one_role_call_site,
        test_router_config_apply_has_no_delegation_policy_arg,
    ):
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as e:  # noqa: BLE001 — guard test, report every failure
            rc = 1
            print(f"FAIL {fn.__name__}: {e}")
    sys.exit(rc)