#!/usr/bin/env python3
"""openbao_unseal_from_sops.py — unseal OpenBao from the sops-encrypted init set.

After a reboot OpenBao comes up **sealed**. Role 02's original unseal path read
``/root/openbao-init.json``, which the operator shreds after sops-encrypting it,
so a reboot left OpenBao sealed with no managed recovery path (observed
2026-09-30). This script closes that gap: it decrypts the sops backing set,
extracts the unseal keys, and drives ``/v1/sys/unseal`` until the service
reports unsealed. Key material is never printed.

The age private key is the root of trust. Preferred source is the NIP-46 bunker
(``--age-key-cmd``, whose stdout is the key); a root-only 0600 file
(``--age-key-file``) is the fallback while the bunker delivery is finished.

Usage:
  openbao_unseal_from_sops.py --check
  openbao_unseal_from_sops.py [--addr URL] [--sops-file PATH]
      [--age-key-file PATH | --age-key-cmd 'CMD'] [--sops-bin PATH]

Exit: 0 = unsealed (or already unsealed); 1 = still sealed / error.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

DEFAULT_ADDR = "http://127.0.0.1:8200"
DEFAULT_SOPS_FILE = "/etc/openbao/secrets.enc.yaml"
DEFAULT_AGE_KEY_FILE = "/etc/openbao/age.key"
DEFAULT_SOPS_BIN = "/usr/local/bin/sops"


def _run(argv: list[str], env: dict, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                          env=env)


def _age_env(args) -> dict:
    """Build the environment sops needs, resolving the age key source."""
    env = dict(os.environ)
    if args.age_key_cmd:
        r = _run(["sh", "-c", args.age_key_cmd], env, timeout=30)
        if r.returncode != 0 or not r.stdout.strip():
            raise RuntimeError(
                f"age-key-cmd failed (rc={r.returncode}); refusing to fall back "
                "silently")
        env["SOPS_AGE_KEY"] = r.stdout.strip()
    elif args.age_key_file:
        env["SOPS_AGE_KEY_FILE"] = args.age_key_file
    return env


def decrypt_init(args) -> dict:
    """Decrypt the sops set and return the parsed init material."""
    env = _age_env(args)
    r = _run([args.sops_bin, "-d", args.sops_file], env, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"sops decrypt failed (rc={r.returncode}): "
                           f"{(r.stderr or '').strip()[:200]}")
    import yaml  # available on the OpenBao host (role 02 installs python3-yaml)
    doc = yaml.safe_load(r.stdout)
    if not isinstance(doc, dict) or not doc.get("unseal_keys_b64"):
        raise RuntimeError("sops set has no unseal_keys_b64")
    return doc


def _http(addr: str, path: str, data: dict | None = None, method: str = "GET"):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(f"{addr.rstrip('/')}{path}", data=body, method=method)
    if body:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"{}")


def seal_status(addr: str) -> bool:
    """True when OpenBao is sealed."""
    return bool(_http(addr, "/v1/sys/seal-status").get("sealed", True))


def unseal(addr: str, keys: list[str], threshold: int) -> bool:
    """Submit keys until unsealed. Returns True when it ends unsealed."""
    for key in keys[:max(1, threshold)]:
        try:
            _http(addr, "/v1/sys/unseal", {"key": key}, method="PUT")
        except urllib.error.HTTPError as exc:  # already-unsealed returns 400
            if exc.code != 400:
                raise
        if not seal_status(addr):
            return True
    return not seal_status(addr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--addr", default=os.environ.get("OPENBAO_ADDR", DEFAULT_ADDR))
    ap.add_argument("--sops-file", default=os.environ.get("OPENBAO_SOPS_FILE",
                                                          DEFAULT_SOPS_FILE))
    ap.add_argument("--age-key-file", default=os.environ.get("OPENBAO_AGE_KEY_FILE",
                                                             DEFAULT_AGE_KEY_FILE))
    ap.add_argument("--age-key-cmd", default=os.environ.get("OPENBAO_AGE_KEY_CMD"))
    ap.add_argument("--sops-bin", default=os.environ.get("SOPS_BIN", DEFAULT_SOPS_BIN))
    ap.add_argument("--check", action="store_true",
                    help="only report seal status; do not unseal")
    args = ap.parse_args(argv)

    sealed = seal_status(args.addr)
    if not sealed:
        print("openbao-unseal: already unsealed")
        return 0
    if args.check:
        print("openbao-unseal: SEALED")
        return 1

    init = decrypt_init(args)
    keys = [str(k) for k in init["unseal_keys_b64"]]
    threshold = int(init.get("unseal_threshold", 3))
    ok = unseal(args.addr, keys, threshold)
    print(f"openbao-unseal: {'unsealed' if ok else 'STILL SEALED'} "
          f"(threshold {threshold})")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (urllib.error.URLError, RuntimeError) as exc:
        print(f"openbao-unseal: {exc}", file=sys.stderr)
        raise SystemExit(1)
