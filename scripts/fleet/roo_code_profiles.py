#!/usr/bin/env python3
"""Generate a Roo Code settings import file from the opencode providers.

Roo Code keeps provider profiles in VS Code SecretStorage (there is no config
file to edit), but it can import them from a JSON file:

    Command Palette -> "Roo Code: Import Settings"

This script reads the opencode config, asks the local router which models it
actually serves, and writes an import file containing one Roo profile per
model (plus the local llama.cpp model). The file contains the router key, so it
is written with mode 0600 and should be deleted after importing.

Usage:
    scripts/fleet/roo_code_profiles.py                 # live router
    scripts/fleet/roo_code_profiles.py --dry-run       # names only, no key
    scripts/fleet/roo_code_profiles.py --models-json f # offline/test
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import stat
import sys
import urllib.error
import urllib.request

DEFAULT_CONFIG = pathlib.Path.home() / ".config/opencode/opencode.json"
DEFAULT_OUT = pathlib.Path.home() / "Downloads/roo-code-settings.json"
DEFAULT_LOCAL_CTX = 16384
DEFAULT_MAX_TOKENS = 32768
DEFAULT_ROUTER_CTX = 131072


def die(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def slug(value: str) -> str:
    """Profile names are display names; keep them readable and stable."""
    value = value.rsplit("/", 1)[-1]
    out = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-").lower()
    return re.sub(r"-{2,}", "-", out) or "model"


def profile_id(name: str) -> str:
    # Roo ids look like "6k20hpiji06"; deterministic so re-imports update.
    return hashlib.sha1(name.encode()).hexdigest()[:11]


def resolve_secret(value: str) -> str:
    """Resolve opencode's {file:...} / {env:...} indirection."""
    if not value:
        return ""
    m = re.fullmatch(r"\{file:(.+)\}", value)
    if m:
        path = pathlib.Path(os.path.expanduser(m.group(1)))
        if not path.exists():
            die(f"secret file not found: {path}")
        return path.read_text().strip()
    m = re.fullmatch(r"\{env:([A-Za-z_][A-Za-z0-9_]*)\}", value)
    if m:
        return os.environ.get(m.group(1), "")
    return value


def normalize_base(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url:
        die("provider has no baseURL")
    if not url.endswith("/v1"):
        url += "/v1"
    return url


def fetch_models(base: str, key: str, timeout: float) -> list[dict]:
    req = urllib.request.Request(base + "/models")
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as exc:
        die(f"{base}/models returned HTTP {exc.code} (is the router key current?)")
    except Exception as exc:  # noqa: BLE001 - operator-facing message
        die(f"cannot reach {base}/models: {exc} (is the ssh tunnel up?)")
    models = data.get("data") if isinstance(data, dict) else data
    if not isinstance(models, list) or not models:
        die(f"{base}/models returned no models")
    return models


def build_profile(
    name: str,
    base: str,
    key: str,
    model_id: str,
    context_window: int,
    max_tokens: int,
) -> dict:
    return {
        "id": profile_id(name),
        "apiProvider": "openai",
        "openAiBaseUrl": base,
        "openAiApiKey": key,
        "openAiModelId": model_id,
        "includeMaxTokens": True,
        "openAiCustomModelInfo": {
            "contextWindow": int(context_window),
            "maxTokens": int(max_tokens),
            "supportsImages": False,
            "supportsPromptCache": False,
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(DEFAULT_CONFIG), help="opencode config")
    ap.add_argument("--out", default=str(DEFAULT_OUT), help="import file to write")
    ap.add_argument("--models-json", help="read /v1/models JSON from a file instead of HTTP")
    ap.add_argument("--timeout", type=float, default=20.0)
    ap.add_argument("--local-ctx", type=int, default=DEFAULT_LOCAL_CTX)
    ap.add_argument("--no-local", action="store_true", help="skip the llama.cpp provider")
    ap.add_argument("--dry-run", action="store_true", help="print profile names only")
    args = ap.parse_args(argv)

    config_path = pathlib.Path(os.path.expanduser(args.config))
    if not config_path.exists():
        die(f"opencode config not found: {config_path}")
    try:
        cfg = json.loads(config_path.read_text())
    except json.JSONDecodeError as exc:
        die(f"{config_path} is not valid JSON: {exc}")

    providers = cfg.get("provider") or {}

    router = providers.get("zaiproxy")
    if not router:
        die("no `zaiproxy` provider in the opencode config")
    base = normalize_base((router.get("options") or {}).get("baseURL", ""))
    key = resolve_secret((router.get("options") or {}).get("apiKey", ""))

    if args.models_json:
        try:
            raw = json.loads(pathlib.Path(args.models_json).read_text())
        except Exception as exc:  # noqa: BLE001
            die(f"cannot read {args.models_json}: {exc}")
        models = raw.get("data") if isinstance(raw, dict) else raw
        if not isinstance(models, list) or not models:
            die(f"{args.models_json} has no model list")
    else:
        models = fetch_models(base, key, args.timeout)

    profiles: dict[str, dict] = {}
    for entry in models:
        model_id = entry.get("id") or entry.get("name")
        if not model_id:
            continue
        name = "zaiproxy-" + slug(model_id)
        if name in profiles:
            continue
        ctx = entry.get("context_window") or DEFAULT_ROUTER_CTX
        profiles[name] = build_profile(
            name, base, key, model_id, ctx, min(DEFAULT_MAX_TOKENS, int(ctx))
        )

    if not args.no_local:
        local = providers.get("localllama")
        if local:
            local_base = normalize_base((local.get("options") or {}).get("baseURL", ""))
            local_key = resolve_secret((local.get("options") or {}).get("apiKey", "")) or "local"
            for model_id in (local.get("models") or {}):
                name = "local-" + slug(model_id)
                profiles.setdefault(
                    name,
                    build_profile(
                        name,
                        local_base,
                        local_key,
                        model_id,
                        args.local_ctx,
                        min(4096, args.local_ctx),
                    ),
                )

    if not profiles:
        die("no profiles were built")

    # Prefer a strong default: GLM 5.3 if present, else the first profile.
    current = "zaiproxy-glm-5.3" if "zaiproxy-glm-5.3" in profiles else next(iter(profiles))
    payload = {
        "providerProfiles": {
            "apiConfigs": profiles,
            "currentApiConfigName": current,
        }
    }

    if args.dry_run:
        print(f"{len(profiles)} profiles (dry run; no key printed):")
        for name, prof in profiles.items():
            print(
                "  %-44s %-46s ctx=%-8s"
                % (name, prof["openAiModelId"], prof["openAiCustomModelInfo"]["contextWindow"])
            )
        print(f"would write: {args.out}")
        return 0

    out = pathlib.Path(os.path.expanduser(args.out))
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(payload, fh, indent=2)
        fh.write("\n")
    os.chmod(out, stat.S_IRUSR | stat.S_IWUSR)

    print(f"wrote {len(profiles)} profiles to {out} (mode 0600)")
    print(f"active profile after import: {current}")
    print("contains the router key - delete the file after importing.")
    print('import: Command Palette -> "Roo Code: Import Settings"')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
