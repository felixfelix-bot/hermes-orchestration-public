#!/usr/bin/env python3
"""openbao_export_to_sops.py — mirror `secret/fleet/*` from OpenBao into sops.

Authority-plane tool (ADR-020 / PLAN-secret-authority-local). The runtime
OpenBao node is a *cache*; this makes the git-tracked sops ciphertext the
durable, local authority so the fleet is fully recoverable without the VPS.

For every top-level path under `secret/fleet/`, the KV-v2 data map is written to
`state/sops/<name>.enc.yaml`, encrypted with the fleet age recipient declared in
`.sops.yaml`. Idempotent: a file is rewritten only when its plaintext differs.

Plaintext never touches persistent disk — it is staged in a tmpfs file
(`/dev/shm`) and shredded after encryption.

Usage:
  openbao_export_to_sops.py                 # export all secret/fleet/* paths
  openbao_export_to_sops.py --dry-run       # report what would change
  openbao_export_to_sops.py --only nostr    # one path
  openbao_export_to_sops.py --check         # exit 1 if any path lacks a sops file

Auth (first match wins):
  --token / BAO_TOKEN
  root_token inside state/sops/secrets.enc.yaml (decrypted via the age key)
Age key (first match wins):
  --age-key / SOPS_AGE_KEY_FILE / ~/.hermes/keys/fleet-age.key /
  ~/.hermes/secrets/age.key
Address (first match wins):
  --addr / BAO_ADDR / OPENBAO_ADDR /
  http://[fd00:db8::1]:8200
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_ADDR = "http://[fd00:db8::1]:8200"
MOUNT = "secret"
PARENT = "fleet"
SHM = "/dev/shm"
SOPS = os.environ.get("SOPS_BIN", "/usr/local/bin/sops")


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _api(addr: str, path: str, token: str, method: str = "GET") -> dict:
    req = urllib.request.Request(addr.rstrip("/") + path, method=method)
    req.add_header("X-Vault-Token", token)
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310
        return json.loads(resp.read().decode("utf-8"))


def list_paths(addr: str, token: str) -> list[str]:
    data = _api(addr, f"/v1/{MOUNT}/metadata/{PARENT}?list=true", token)
    return sorted(data.get("data", {}).get("keys", []))


def read_path(addr: str, token: str, name: str) -> dict:
    data = _api(addr, f"/v1/{MOUNT}/data/{PARENT}/{name}", token)
    return normalize(data.get("data", {}).get("data", {}))


def _decode(value):
    """Decode a JSON-encoded string value to its structure.

    Some seeders (e.g. `seed_wifi_profiles.py`) publish lists/dicts as JSON
    *strings* because KV-v2 is untyped. The sops authority keeps the structured
    form, so decode only when the result is a list/dict (never a bare scalar).
    """
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in "[{":
            try:
                parsed = json.loads(s)
            except ValueError:
                return value
            if isinstance(parsed, (list, dict)):
                return parsed
    return value


def normalize(data: dict) -> dict:
    return {k: _decode(v) for k, v in data.items()} if isinstance(data, dict) else data


def resolve_age_key(explicit: str | None) -> Path:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    if os.environ.get("SOPS_AGE_KEY_FILE"):
        candidates.append(Path(os.environ["SOPS_AGE_KEY_FILE"]))
    home = Path.home()
    candidates += [home / ".hermes/keys/fleet-age.key",
                   home / ".hermes/secrets/age.key"]
    for c in candidates:
        if c.is_file():
            return c
    raise SystemExit("no age key found (checked --age-key, SOPS_AGE_KEY_FILE, "
                     "~/.hermes/keys/fleet-age.key, ~/.hermes/secrets/age.key)")


def age_env(age_key: Path) -> dict:
    env = dict(os.environ)
    env["SOPS_AGE_KEY_FILE"] = str(age_key)
    return env


def sops_decrypt(path: Path, env: dict) -> dict | None:
    try:
        out = subprocess.run([SOPS, "--decrypt", str(path)], env=env,
                             capture_output=True, text=True, timeout=60, check=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None
    try:
        import yaml  # noqa: PLC0415
        return yaml.safe_load(out.stdout) or {}
    except Exception:
        return None


def sops_encrypt(data: dict, dest: Path, env: dict) -> None:
    import yaml  # noqa: PLC0415
    payload = yaml.safe_dump(data, sort_keys=True, default_flow_style=False)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix="o2s-", dir=SHM, suffix=".yaml")
        with os.fdopen(fd, "w") as fh:
            fh.write(payload)
        subprocess.run(
            [SOPS, "--encrypt", "--input-type", "yaml", "--output-type", "yaml",
             "--filename-override", str(dest), "--output", str(dest), tmp],
            env=env, check=True, capture_output=True, text=True, timeout=60)
    finally:
        if tmp and os.path.exists(tmp):
            try:
                with open(tmp, "wb") as fh:
                    fh.write(b"\0" * os.path.getsize(tmp))
            except OSError:
                pass
            os.unlink(tmp)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Export secret/fleet/* to sops")
    ap.add_argument("--addr", default=os.environ.get("BAO_ADDR")
                    or os.environ.get("OPENBAO_ADDR") or DEFAULT_ADDR)
    ap.add_argument("--token", default=os.environ.get("BAO_TOKEN"))
    ap.add_argument("--age-key", default=None)
    ap.add_argument("--repo", default=None)
    ap.add_argument("--only", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true",
                    help="exit 1 if any secret/fleet path lacks a sops file")
    args = ap.parse_args(argv)

    repo = Path(args.repo) if args.repo else repo_root()
    dest_dir = repo / "state/sops"
    age_key = resolve_age_key(args.age_key)
    env = age_env(age_key)

    token = args.token
    if not token:
        secrets_file = dest_dir / "secrets.enc.yaml"
        blob = sops_decrypt(secrets_file, env) or {}
        token = blob.get("root_token")
        if not token:
            raise SystemExit("no token: pass --token/BAO_TOKEN or provide "
                             "root_token in state/sops/secrets.enc.yaml")

    names = [args.only] if args.only else list_paths(args.addr, token)
    print(f"address: {args.addr}\npaths:   {', '.join(names)}")

    missing, changed, unchanged = [], [], []
    for name in names:
        dest = dest_dir / f"{name}.enc.yaml"
        exists = dest.is_file()
        if args.check:
            (unchanged if exists else missing).append(name)
            if not exists:
                print(f"  MISSING  {dest.relative_to(repo)}")
            continue
        data = read_path(args.addr, token, name)
        current = sops_decrypt(dest, env) if exists else None
        if exists and current == data:
            unchanged.append(name)
            print(f"  unchanged {dest.name}")
            continue
        changed.append(name)
        if args.dry_run:
            print(f"  would write {dest.name} ({len(data)} keys)"
                  if exists else f"  would create {dest.name} ({len(data)} keys)")
            continue
        sops_encrypt(data, dest, env)
        print(f"  wrote {dest.name} ({len(data)} keys)")

    if args.check:
        if missing:
            print(f"\nFAIL: {len(missing)} path(s) without sops backing: "
                  f"{', '.join(missing)}", file=sys.stderr)
            return 1
        print(f"\nOK: all {len(unchanged)} path(s) have sops backing")
        return 0

    print(f"\nchanged={len(changed)} unchanged={len(unchanged)}"
          + (" (dry-run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
