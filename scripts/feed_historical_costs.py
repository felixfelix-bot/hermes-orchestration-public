#!/usr/bin/env python3
"""feed_historical_costs.py — re-derive per-endpoint price models from api_calls.

WHY THIS EXISTS (2026-10-13)
----------------------------
`scripts/engine/src/primary_router.py` and the proxy's ShadowHook both try to
seed their PriceKalman filters from converged historical rates via

    from scripts.feed_historical_costs import load_historical_rates

…but the module never existed in this repo. The import is wrapped in try/except,
so the router silently fell back to the static `_SEED_COSTS` guesses. The
endpoint models were therefore never re-derived from real data.

This module closes that gap AND couples the re-derivation to attribution
completeness: the operator requirement is to "re-derive endpoint models on
**complete** data". Deriving $/M from a window where ~50% of rows were
unattributed produces exactly the wrong model, so `derive_endpoint_models`
refuses (returns {}) while the unattributed share exceeds `max_unattributed`,
unless `allow_incomplete=True` is passed explicitly.

Source of truth
---------------
Rates are derived from the `api_calls` ledger (cost_usd / total_tokens), NOT
from `daily_spend`. The 2026-08-21 reform found `daily_spend` was itself
computed FROM the same api_calls estimates — deriving endpoint models from it is
circular. `api_calls.cost_source` is carried through so callers can weight
'measured' rows above 'estimated' ones.

Usage
-----
    python3 scripts/feed_historical_costs.py --days 7                # derive
    python3 scripts/feed_historical_costs.py --days 7 --json
    python3 scripts/feed_historical_costs.py --days 7 --allow-incomplete
Exit: 0 derived, 3 attribution incomplete (refused), 2 no data.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import sqlite3
import sys
import time
from pathlib import Path

DEFAULT_DB = os.path.expanduser("~/.hermes/bot/zai_usage.db")
DEFAULT_DAYS = 7
MIN_TOKENS = 10_000          # a provider-model needs this much signal to be modelled
SYNTHETIC_PREFIX = "auto:"   # sync with zai_proxy.ATTRIB_SYNTHETIC_PREFIX

_HERE = Path(__file__).resolve()
_REPO_ROOT = _HERE.parent.parent


def _load_guard():
    """Load the canonical completeness measure from the fleet guard script.

    Reused rather than re-implemented so the 'complete data' definition can only
    drift in one place.
    """
    path = _REPO_ROOT / "scripts" / "fleet" / "session_attribution_guard.py"
    spec = importlib.util.spec_from_file_location("_session_attribution_guard", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_session_attribution_guard"] = mod
    spec.loader.exec_module(mod)
    return mod


# api_calls.key_name -> the router's provider namespace. Extend as lanes are added.
_KEY_TO_PROVIDER = {
    "zai": "ours",
    "ours": "ours",
    "friend": "friend",
    "ollama_cloud": "ollama_cloud",
    "ollama": "ollama_cloud",
    "ppq": "ppq",
    "openrouter": "openrouter",
    "deepinfra": "deepinfra",
    "deepseek": "deepseek",
}

# Legacy `daily_spend.tier` names -> provider (kept for backward compatibility;
# the skills reference feed_historical_costs._tier_to_provider()).
_TIER_TO_PROVIDER = {
    "ours": "ours",
    "friend": "friend",
    "zai": "ours",
    "ollama_cloud": "ollama_cloud",
    "ollama": "ollama_cloud",
    "ppq": "ppq",
    "openrouter": "openrouter",
    "deepinfra": "deepinfra",
    "deepseek": "deepseek",
    "unknown": None,
}


def _tier_to_provider(tier: str | None) -> str | None:
    """Map a daily_spend/api_calls tier name to the router provider namespace."""
    if not tier:
        return None
    return _TIER_TO_PROVIDER.get(str(tier).strip().lower())


def attribution_completeness(db: str = DEFAULT_DB, days: float = DEFAULT_DAYS,
                             *, now: float | None = None) -> dict:
    """Unattributed share (NULL or `auto:` synthetic) of the derivation window."""
    guard = _load_guard()
    rep = guard.evaluate(db, window_hours=days * 24.0, threshold=0.10,
                         now=now, allow_empty=True)
    return {
        "total": rep["total"],
        "null": rep["null"],
        "synthetic": rep["synthetic"],
        "true": rep["true"],
        "unattributed_share": rep["unattributed_share"],
        "null_share": rep["null_share"],
        "synthetic_share": rep["synthetic_share"],
        "error": rep.get("error"),
    }


def derive_endpoint_models(db: str = DEFAULT_DB, days: float = DEFAULT_DAYS, *,
                           now: float | None = None,
                           require_complete: bool = True,
                           max_unattributed: float = 0.10) -> dict:
    """Derive {provider: {rate_per_m, calls, tokens, measured_share}} from api_calls.

    Returns {} (no model) when the DB is unreadable, has no qualifying rows, or
    — unless ``require_complete`` is False — when the unattributed share of the
    window exceeds ``max_unattributed``. Never raises.
    """
    if now is None:
        now = time.time()
    comp = attribution_completeness(db, days, now=now)
    if comp.get("error"):
        return {}
    if (require_complete and comp["total"] > 0
            and comp["unattributed_share"] > max_unattributed):
        return {}

    since = now - days * 86400.0
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            rows = con.execute(
                "SELECT key_name, "
                "  SUM(total_tokens), SUM(cost_usd), COUNT(*), "
                "  SUM(CASE WHEN cost_source='measured' THEN 1 ELSE 0 END) "
                "FROM api_calls "
                "WHERE ts >= ? AND total_tokens > 0 AND cost_usd IS NOT NULL "
                "GROUP BY key_name",
                (since,)).fetchall()
        finally:
            con.close()
    except Exception:
        return {}

    models: dict[str, dict] = {}
    for key_name, tokens, spend, calls, measured in rows:
        provider = _KEY_TO_PROVIDER.get((key_name or "").strip().lower())
        if not provider:
            continue
        tokens = float(tokens or 0)
        spend = float(spend or 0)
        if tokens < MIN_TOKENS or spend <= 0:
            continue
        m = models.setdefault(provider, {"tokens": 0.0, "spend": 0.0,
                                         "calls": 0, "measured": 0})
        m["tokens"] += tokens
        m["spend"] += spend
        m["calls"] += int(calls or 0)
        m["measured"] += int(measured or 0)

    out: dict[str, dict] = {}
    for provider, m in models.items():
        if m["tokens"] <= 0:
            continue
        rate = m["spend"] / m["tokens"] * 1_000_000.0
        # Finiteness gate: a NaN/inf rate must NEVER enter an endpoint model.
        # Observed live 2026-10-14: the (shadowed, now-bypassed) legacy loader
        # returned `nan` for a zero-token lane, the proxy logged `$nan/M`, and
        # PriceKalman raised `invalid value encountered in matmul` — a NaN
        # poisons the filter state and all downstream endpoint models. Drop the
        # offending provider rather than emitting a model the caller cannot use.
        if not math.isfinite(rate):
            continue
        out[provider] = {
            "rate_per_m": round(rate, 6),
            "calls": m["calls"],
            "tokens": int(m["tokens"]),
            "measured_share": round(m["measured"] / m["calls"], 4) if m["calls"] else 0.0,
        }
    return out


def load_historical_rates(seed_costs: dict | None = None, db: str = DEFAULT_DB,
                          days: float = DEFAULT_DAYS, *,
                          allow_incomplete: bool = False) -> dict:
    """Legacy entrypoint used by primary_router + ShadowHook.

    Returns {provider: rate_per_m} for providers with a complete-enough model.
    Returns {} when attribution is incomplete (callers fall back to seed_costs)
    unless ``allow_incomplete`` is set. Never raises.
    """
    try:
        models = derive_endpoint_models(
            db, days, require_complete=not allow_incomplete)
    except Exception:
        return {}
    rates = {p: m["rate_per_m"] for p, m in models.items() if m["rate_per_m"] > 0}
    if not rates and seed_costs:
        # Structural completeness: keep the caller's known providers, but do NOT
        # invent rates — an empty dict signals "use seeds" to the caller.
        return {}
    return rates


def _report(db: str, days: float, *, now: float | None = None) -> tuple[int, dict]:
    comp = attribution_completeness(db, days, now=now)
    if comp.get("error"):
        return 3, {"completeness": comp, "models": {}, "reason": comp["error"]}
    if comp["total"] == 0:
        return 2, {"completeness": comp, "models": {}, "reason": "no_data"}
    if comp["unattributed_share"] > 0.10:
        return 3, {"completeness": comp, "models": {},
                   "reason": "attribution_incomplete"}
    return 0, {"completeness": comp,
               "models": derive_endpoint_models(db, days, now=now),
               "reason": "complete"}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--days", type=float, default=DEFAULT_DAYS)
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--allow-incomplete", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.allow_incomplete:
        comp = attribution_completeness(args.db, args.days, now=args.now)
        models = derive_endpoint_models(args.db, args.days, now=args.now,
                                        require_complete=False)
        rc, payload = (0 if models else 2), {"completeness": comp,
                                             "models": models,
                                             "reason": "forced_incomplete"}
    else:
        rc, payload = _report(args.db, args.days, now=args.now)

    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"endpoint-model derivation: rc={rc} reason={payload['reason']}")
        print(f"  window {args.days}d, {payload['completeness']['total']} calls, "
              f"unattributed {payload['completeness']['unattributed_share']*100:.1f}%")
        for p, m in sorted(payload["models"].items()):
            print(f"  {p:15s} ${m['rate_per_m']:.6f}/M  "
                  f"({m['calls']} calls, measured {m['measured_share']*100:.0f}%)")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
