#!/usr/bin/env python3
"""migrate_codex_credential — make the router the SINGLE holder of the Codex
OAuth credential, idempotently, as code (t_983e7570 follow-up).

Background: `hermes auth add openai-codex --type oauth` writes the credential to
the ACTIVE profile's store (e.g. ``~/.hermes/profiles/manager/auth.json`` ->
``credential_pool["openai-codex"]``), but the flat-router's holder reads the base
store ``~/.hermes/auth.json``. Historically this left the lane with no usable
credential. This migration:

  1. copies the credential into ``~/.hermes/auth.json`` in BOTH shapes:
     ``providers["openai-codex"]["tokens"]`` (what the deployed holder reads) and
     ``credential_pool["openai-codex"]`` (what current Hermes writes);
  2. removes ``openai-codex`` from the profile store(s), so exactly one holder
     (the router) refreshes the rotating token family.

Idempotent: a re-run with the base already populated is a no-op. Backs up every
file it touches (suffix ``.bak-codexmove-<ts>``). Never prints token values.

Usage:  python3 scripts/engine/migrate_codex_credential.py [--profile manager]
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import pathlib
import shutil
import time


def _account_id(access: str) -> str:
    try:
        payload = access.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return (claims.get("https://api.openai.com/auth") or {}).get("chatgpt_account_id", "")
    except Exception:                                          # noqa: BLE001
        return ""


def _pair(entry: dict) -> dict | None:
    if not isinstance(entry, dict):
        return None
    acc, ref = entry.get("access_token"), entry.get("refresh_token")
    if not (isinstance(acc, str) and acc.strip() and isinstance(ref, str) and ref.strip()):
        return None
    return {"access_token": acc.strip(), "refresh_token": ref.strip()}


def _read(path: pathlib.Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:                                          # noqa: BLE001
        return {}


def _write(path: pathlib.Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def migrate(profile: str = "manager", home: pathlib.Path | None = None,
            *, dry_run: bool = False) -> dict:
    home = home or pathlib.Path.home()
    base = home / ".hermes" / "auth.json"
    prof = home / ".hermes" / "profiles" / profile / "auth.json"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

    b = _read(base)
    m = _read(prof)

    # already done? base has the pair and the profile no longer does -> no-op
    entry = None
    for e in (m.get("credential_pool", {}) or {}).get("openai-codex", []) or []:
        entry = _pair(e)
        if entry:
            break
    base_has = _pair((b.get("providers", {}) or {}).get("openai-codex", {}).get("tokens", {}))
    if base_has and not entry:
        return {"changed": False, "reason": "already migrated"}

    if not entry:
        return {"changed": False, "reason": f"no usable credential in {prof}"}

    if not dry_run:
        for src in (base, prof):
            if src.exists():
                shutil.copy2(src, src.with_name(src.name + f".bak-codexmove-{stamp}"))

    providers = b.get("providers")
    if not isinstance(providers, dict):
        providers = b["providers"] = {}
    providers["openai-codex"] = {
        "tokens": dict(entry),
        **({"account_id": _account_id(entry["access_token"])}
           if _account_id(entry["access_token"]) else {}),
        "auth_mode": "chatgpt",
        "last_refresh": stamp,
    }
    pool = b.get("credential_pool")
    if not isinstance(pool, dict):
        pool = b["credential_pool"] = {}
    pool_entry = dict(entry)
    pool_entry.setdefault("source", "manual:device_code")
    pool_entry["last_refresh"] = stamp
    pool["openai-codex"] = [pool_entry]
    b["updated_at"] = stamp

    mpool = m.get("credential_pool")
    if isinstance(mpool, dict):
        mpool.pop("openai-codex", None)
    m["updated_at"] = stamp

    if not dry_run:
        _write(base, b)
        _write(prof, m)

    return {"changed": True, "base": str(base), "profile": str(prof),
            "backup_suffix": f".bak-codexmove-{stamp}", "dry_run": dry_run}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default="manager")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    result = migrate(args.profile, dry_run=args.dry_run)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
