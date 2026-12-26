#!/usr/bin/env python3
"""D8 — can `provider: auto` resolve to the metered opencode provider? (read-only)

Path P11 is "the Hermes runtime ships its own first-class OpenCode Go provider
pointing straight at https://opencode.ai/zen/go/v1". The 2026-10-15/16 passes
established it is *dormant* by grepping configs for an explicit selector.

This probe answers the sharper question the grep cannot: even with NO explicit
selector, could the ~12 `provider: auto` aux blocks (and any other `auto` call
site) land on the metered provider through the runtime's own auto-resolution?

It loads a profile's `.env` the way the runtime does, then calls the runtime's
real resolver (`hermes_cli.auth.resolve_provider`) with requested="auto".

Resolution order (auth.py:2027-2036 docstring, verified against the code):
  1. explicit CLI api_key/base_url          -> openrouter
  2. config.yaml `model.provider`           <- live configs say "zai"
  3. OPENAI_API_KEY / OPENROUTER_API_KEY    <- OPENROUTER_API_KEY is set
  4. OpenRouter credential pool             -> openrouter
  5. provider-specific env keys             <- registry ORDER decides
  6. auth.json active_provider (OAuth)
  7. AWS Bedrock
  8. error

Why it cannot reach opencode-go here: stage 2 short-circuits on the live
`model.provider: zai`, and even if it did not, stage 3 short-circuits on the
exported OPENROUTER_API_KEY; and in stage 5 the registry declares `zai`
(auth.py:316, env GLM_API_KEY — SET in the manager profile) BEFORE
`opencode-go` (auth.py:465), so the env loop returns `zai` first.

Read-only: it reads a .env and calls a pure-ish resolver. No writes, no changes.

Usage: python3 scripts/fleet/d8_oc_provider_resolution_check.py [profile]
Exit:  0 = resolved to a non-metered provider (expected); 2 = resolution failed;
       3 = resolved to the metered provider (a real finding).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HOME = Path.home()
AGENT = HOME / ".hermes" / "hermes-agent"
PROFILES = HOME / ".hermes" / "profiles"
METERED = {"opencode-go", "opencode-zen"}


def load_profile_env(profile: str) -> list[str]:
    """Export the profile .env into os.environ (names only are ever printed)."""
    envfile = PROFILES / profile / ".env"
    loaded: list[str] = []
    if not envfile.is_file():
        return loaded
    for raw in envfile.read_text(errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and val and not os.environ.get(key):
            os.environ[key] = val
            loaded.append(key)
    return loaded


def main() -> int:
    profile = sys.argv[1] if len(sys.argv) > 1 else "manager"
    if not AGENT.is_dir():
        print(f"FAIL: runtime not found at {AGENT}")
        return 2
    os.environ["HERMES_PROFILE"] = profile
    sys.path.insert(0, str(AGENT))

    loaded = load_profile_env(profile)
    print(f"profile={profile}  .env keys loaded: {len(loaded)}")
    for key in sorted(loaded):
        if "OPENCODE" in key or "OPENROUTER" in key or key.startswith(("GLM", "ZAI", "Z_AI")):
            print(f"  relevant env present: {key}")

    try:
        from hermes_cli.auth import PROVIDER_REGISTRY, resolve_provider
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: cannot import the runtime resolver: {type(exc).__name__}: {exc}")
        return 2

    print(f"opencode-go declared in PROVIDER_REGISTRY: {'opencode-go' in PROVIDER_REGISTRY}")
    order = [pid for pid, c in PROVIDER_REGISTRY.items()
             if getattr(c, "auth_type", None) == "api_key" and pid not in {"copilot", "lmstudio"}]
    if {"zai", "opencode-go"} <= set(order):
        print(f"api_key providers in auto-loop ORDER: zai at #{order.index('zai')}, "
              f"opencode-go at #{order.index('opencode-go')}")
    else:
        print(f"api_key providers in auto-loop ORDER: {order}")

    try:
        resolved = resolve_provider(requested="auto")
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL: resolve_provider('auto') raised {type(exc).__name__}: {exc}")
        return 2

    print(f"resolve_provider('auto') -> {resolved!r}")
    if resolved in METERED:
        print("FINDING: 'auto' CAN reach the metered provider — every provider:auto call site "
              "is a live path to the $10/mo allowance, and it bypasses zai_proxy.py.")
        return 3
    print("VERDICT: 'auto' resolves to a NON-metered provider; provider:auto is NOT a "
          "path to the opencode_go allowance.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
