#!/usr/bin/env python3
"""Behaviour proof for the price-based allocation policy (2026-09-27).

Shows the target routing (GLM-5.3 -> z.ai while z.ai has headroom) produced by
PRICES ALONE from the versioned config, and shows it does NOT happen when the
opportunity weight is disabled (k=0) — proving the weight, not a rule, is what
produces the ordering.

Run:
  /home/fleet/.hermes/hermes-agent/venv/bin/python \
      scripts/governance/price_allocation_proof.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
ENG = ROOT / "scripts" / "engine"
sys.path.insert(0, str(ENG))
sys.path.insert(0, str(ENG / "src"))
import flat_router  # noqa: E402

GLM53 = "glm-5.3"
REPO_STATE = ROOT / "state" / "fleet"


def _use(dirp: str) -> None:
    os.environ["HERMES_ALLOCATION_CONFIG_DIR"] = dirp
    flat_router._reset_alloc_config_cache()


def _scenario(name: str, ours_used: float, ollama_used: float, k: float | None) -> str:
    """Write a config variant (z.ai/ollama partial use) and return its dir."""
    d = Path(tempfile.mkdtemp(prefix=f"alloc-{name}-"))
    cap = json.loads((REPO_STATE / "lane_capacity.json").read_text())
    cap["lanes"]["ours"]["used"] = ours_used
    cap["lanes"]["ours"]["remaining"] = round(1.0 - ours_used, 6)
    cap["lanes"]["friend"]["used"] = ours_used
    cap["lanes"]["friend"]["remaining"] = round(1.0 - ours_used, 6)
    cap["lanes"]["ollama_cloud"]["used"] = ollama_used
    cap["lanes"]["ollama_cloud"]["remaining"] = int(500e6 - ollama_used)
    (d / "lane_capacity.json").write_text(json.dumps(cap))
    (d / "lane_model_coverage.json").write_text(
        (REPO_STATE / "lane_model_coverage.json").read_text())
    pol = json.loads((REPO_STATE / "allocation_policy.json").read_text())
    if k is not None:
        pol["opportunity"]["k"] = k
    (d / "allocation_policy.json").write_text(json.dumps(pol))
    return str(d)


def _dump(label: str, lanes, costs) -> str:
    sel = flat_router._select_by_price(GLM53, lanes, costs)
    rows = []
    for ln in lanes:
        p = flat_router.allocation_price(ln, GLM53, costs[ln])
        rows.append(f"    {ln:16s} dep={flat_router._depletion_mult(ln):9.3f} "
                    f"opp={flat_router._opportunity_weight(ln, GLM53):6.3f} "
                    f"price={p:.6f}")
    return (f"  {label}\n" + "\n".join(rows) +
            f"\n    => routed to: {sel}\n")


def main() -> int:
    lanes = ["ours", "ollama_cloud"]
    costs = {"ours": flat_router.MIN_EFFECTIVE_PRICE, "ollama_cloud": flat_router.MIN_EFFECTIVE_PRICE}
    out = []
    out.append("== REAL seeded state (all subscriptions spent) — cascade to PAYGO ==")
    _use(str(REPO_STATE))
    cascade = lanes + ["deepinfra", "openrouter"]
    ccosts = dict(costs, deepinfra=0.0518, openrouter=0.0623)  # converged paygo prices
    out.append(_dump("real state incl. paygo", cascade, ccosts))
    out.append(f"  oc2 vs oc depletion (both 500M/week, both spent): "
               f"{flat_router._raw_depletion_mult('ollama_cloud_2'):.1f} vs "
               f"{flat_router._raw_depletion_mult('ollama_cloud'):.1f}")

    out.append("== TARGET: z.ai has headroom, weight ACTIVE (k=4) ==")
    _use(_scenario("headroom", 0.3, 0.3, None))
    out.append(_dump("weight active", lanes, costs))

    out.append("== COUNTERFACTUAL: same state, opportunity weight DISABLED (k=0) ==")
    _use(_scenario("k0", 0.3, 0.3, 0.0))
    out.append(_dump("weight = 1 (k=0)", lanes, costs))

    out.append("== z.ai EXHAUSTED, ollama has headroom ==")
    _use(_scenario("dry", 1.0, 0.3, None))
    out.append(_dump("z.ai dry", lanes, costs))

    out.append("== PRESERVATION: an irreplaceable model is NOT priced out ==")
    d = Path(tempfile.mkdtemp(prefix="alloc-preserve-"))
    (d / "lane_capacity.json").write_text(json.dumps({"lanes": {
        "ollama_cloud": {"kind": "subscription", "window": "weekly", "included": 500e6,
                         "used": 250e6, "remaining": 250e6, "burn_rate": None},
        "telnyx": {"kind": "subscription", "window": "monthly", "included": 1.0,
                   "used": 1.0, "remaining": 0.0, "burn_rate": None},
        "opencode_go": {"kind": "paygo", "window": "none"}}}))
    (d / "lane_model_coverage.json").write_text(json.dumps({"lanes": {
        "ollama_cloud": {"models": ["kimi-k3", "glm-5.3"], "lane_scarcity": 1.0},
        "telnyx": {"models": ["kimi-k3"], "lane_scarcity": 0.5},
        "opencode_go": {"models": ["glm-5.3"], "lane_scarcity": 0.375}}}))
    (d / "allocation_policy.json").write_text((REPO_STATE / "allocation_policy.json").read_text())
    _use(str(d))
    out.append(f"    kimi-k3 on ollama_cloud: fungibility={flat_router._fungibility('kimi-k3','ollama_cloud'):.3f} "
               f"opp={flat_router._opportunity_weight('ollama_cloud','kimi-k3'):.3f} "
               f"price={flat_router.allocation_price('ollama_cloud','kimi-k3',0.001):.6f}")
    out.append(f"    glm-5.3 on same lane:   opp={flat_router._opportunity_weight('ollama_cloud','glm-5.3'):.3f} "
               f"(fungible -> premium)")

    print("\n".join(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
