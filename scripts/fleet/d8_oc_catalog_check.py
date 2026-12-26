#!/usr/bin/env python3
"""D8 re-derivation: the opencode CLI consumer path (P10).

Reads the deployed opencode CLI config and reports:
  * the top-level default model (the id every interactive session starts on),
  * the zaiproxy provider baseURL (does it go through the local proxy?),
  * how many catalog ids are pinned,
  * WHICH of those ids opencode_go (the flat $10/mo allowance lane) can serve.

An id opencode_go declares and the catalog exposes is a one-keystroke path onto
the allowance lane. Exit code is informational only (read-only probe).

Usage:  python3 scripts/fleet/d8_oc_catalog_check.py [path-to-opencode.json]
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

DEFAULT_CFG = Path.home() / ".config" / "opencode" / "opencode.json"
PROVIDER = "zaiproxy"

# flat_router.PROVIDER_MODELS["opencode_go"] — the flat $10/mo allowance lane.
# Re-derive from the deployed router if importable; fall back to the literal set.
FALLBACK_OC_MODELS = {
    "glm-5.2",
    "glm-5.3",
    "kimi-k3",
    "kimi-k2.7-code",
    "deepseek/deepseek-v4-pro",
}


def oc_models() -> set[str]:
    bot = Path.home() / ".hermes" / "bot"
    if bot.is_dir():
        sys.path.insert(0, str(bot))
        cwd = os.getcwd()
        try:
            os.chdir(bot)
            import flat_router  # type: ignore

            return set(flat_router.PROVIDER_MODELS.get("opencode_go", []))
        except Exception as exc:  # noqa: BLE001 - probe must never fail hard
            print(f"# live router unavailable ({type(exc).__name__}: {exc}); using literal set")
        finally:
            os.chdir(cwd)
    return set(FALLBACK_OC_MODELS)


def evaluate(doc: dict, oc: set[str], provider: str = PROVIDER) -> dict:
    """Pure: classify a parsed opencode config against the opencode_go id set.

    verdict:
      "default"      — the CLI's own default is an OC-servable id AND it is
                       addressed to THIS provider (the local proxy) -> P10 live
      "catalog_only" — no such default, but the picker exposes OC-servable ids
      "closed"       — nothing in the catalog can reach the allowance lane

    A default addressed to another provider (e.g. `routstr/glm-5.3`) is NOT a
    P10 default: that provider does not resolve through the flat router, so it
    cannot reach the allowance lane. Same for a bare id with no provider prefix.
    """
    p = doc.get("provider", {}).get(provider, {})
    ids = set(p.get("models", {}))
    reach = sorted(ids.intersection(oc))
    default = str(doc.get("model", ""))
    head, sep, tail = default.partition("/")
    if sep and head == provider and tail in oc:
        verdict = "default"
    elif reach:
        verdict = "catalog_only"
    else:
        verdict = "closed"
    return {
        "default": default,
        "provider_name": p.get("name"),
        "base_url": p.get("options", {}).get("baseURL"),
        "ids": ids,
        "reach": reach,
        "tier_aliases": sorted(i for i in ids if i.startswith("tier/")),
        "verdict": verdict,
    }


VERDICT_LINE = {
    "default": "VERDICT: the DEFAULT model is opencode_go-servable -> P10 is live.",
    "catalog_only": "VERDICT: catalog exposes opencode_go-servable ids -> P10 is live (not default).",
    "closed": "VERDICT: no opencode_go-servable id in the catalog -> P10 closed.",
}


def main() -> int:
    cfg = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CFG
    if not cfg.is_file():
        print(f"FAIL: {cfg} not found")
        return 1

    r = evaluate(json.loads(cfg.read_text()), oc_models())
    print(f"config:            {cfg}")
    print(f"default model:     {r['default']}")
    print(f"provider '{PROVIDER}':    name={r['provider_name']!r} baseURL={r['base_url']!r}")
    print(f"catalog ids:       {len(r['ids'])}")
    print(f"opencode_go serves: {sorted(oc_models())}")
    print(f"PATH ids exposed:  {r['reach']}")
    print(f"tier aliases:      {r['tier_aliases']}")
    print(VERDICT_LINE[r["verdict"]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
