#!/usr/bin/env python3
"""verify_ollama_lanes.py — audit Ollama lane identity/fingerprints (no secret output)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def module_search_paths(script_dir: Path | None = None) -> list[Path]:
    """Candidate dirs containing ollama_lanes.py in repo and deployed layouts."""
    here = Path(script_dir or _HERE).resolve()
    home = Path.home()
    cands = [
        here / "src",                              # deployed: <bot>/src/ollama_lanes.py
        here.parent / "engine" / "src",            # repo: scripts/fleet -> scripts/engine/src
        here.parent / "scripts" / "engine" / "src",
        home / ".hermes" / "bot" / "src",
        home / ".hermes" / "scripts",
    ]
    out: list[Path] = []
    for c in cands:
        try:
            if c.is_dir() and c not in out:
                out.append(c)
        except OSError:
            continue
    return out


for _p in module_search_paths():
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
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
            if k.startswith("OLLAMA_CLOUD_API_KEY"):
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
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or
                       f"/run/user/{os.getuid()}")
    paths = [Path(x) for x in args.env_file] or [
        runtime_dir / "hermes-openbao" / "providers.env",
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
