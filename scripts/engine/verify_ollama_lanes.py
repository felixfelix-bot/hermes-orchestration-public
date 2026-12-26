#!/usr/bin/env python3
"""verify_ollama_lanes.py — audit Ollama lane identity/fingerprints (no secret output)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "engine" / "src"))
import ollama_lanes  # noqa: E402


def _read_env(paths: list[Path]) -> dict[str, str]:
    vals: dict[str, str] = {}
    for p in paths:
        if not p.is_file():
            continue
        for raw in p.read_text(errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            line = line.removeprefix("export ").strip()
            k, _, v = line.partition("=")
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k in ("OLLAMA_CLOUD_API_KEY", "OLLAMA_CLOUD_API_KEY_2",
                     "OLLAMA_CLOUD_API_KEY_4_SLEEPY_EASLEY_477"):
                vals.setdefault(k, v)
    for k in list(vals):
        if os.environ.get(k):
            vals[k] = os.environ[k]
    return vals


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--registry", default=None)
    ap.add_argument("--env-file", action="append", default=[])
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    paths = [Path(x) for x in args.env_file] or [
        Path.home() / ".hermes" / ".env",
        Path.home() / ".hermes" / "profiles" / "manager" / ".env",
        Path.home() / ".hermes" / "bot" / ".env",
    ]
    registry = ollama_lanes.load_registry(args.registry)
    env = _read_env(paths)
    errors = ollama_lanes.audit_lanes(env, registry)
    rows = []
    for lane, meta in (registry.get("lanes") or {}).items():
        key = env.get(str(meta.get("key_env") or ""), "")
        rows.append({
            "lane": lane,
            "account_alias": meta.get("account_alias"),
            "plan": meta.get("plan"),
            "quota_windows": meta.get("quota_windows"),
            "key_env": meta.get("key_env"),
            "key_fp": ollama_lanes.key_fingerprint(key),
            "present": bool(key),
        })
    if args.json:
        print(json.dumps({"ok": not errors, "errors": errors, "lanes": rows}, indent=2))
    else:
        for r in rows:
            print(f"{r['lane']:18} alias={r['account_alias']} plan={r['plan']} fp={r['key_fp'] or '-'} present={r['present']}")
        for e in errors:
            print("ERROR:", e, file=sys.stderr)
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
