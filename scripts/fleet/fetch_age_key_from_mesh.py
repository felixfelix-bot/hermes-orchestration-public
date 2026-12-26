#!/usr/bin/env python3
"""fetch_age_key_from_mesh.py — transiently fetch the sops age key at boot.

Runs ON an OpenBao host (e.g. node-c) as the unseal unit's
`--age-key-cmd`: it prints the age key to stdout, so the unseal script can set
`SOPS_AGE_KEY` in memory. Nothing durable is written to the OpenBao host.

The local authority node side exposes the key only through a **forced SSH
command** (`scripts/fleet/age_key_serve.sh`) bound to the fetcher's key in
authorized_keys — the requested command is ignored.

Exit is non-zero if no authority host yields a valid key, so the unseal unit
refuses to fall back silently.

Usage:
  fetch_age_key_from_mesh.py --host fd97:...:dee8 --host node-b \\
      --user fleet --key ~/.ssh/id_fleet
"""
from __future__ import annotations

import argparse
import subprocess
import sys

AGE_PREFIX = "AGE-SECRET-KEY-1"


def fetch(host: str, user: str, key: str, timeout: int) -> str | None:
    remote = "grep -h '^AGE-SECRET-KEY-1' \"$HOME/.hermes/keys/fleet-age.key\""
    cmd = [
        "ssh", "-i", key, "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"ConnectTimeout={timeout}",
        f"{user}@{host}", remote,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 5)
    except (subprocess.TimeoutExpired, OSError):
        return None
    out = (r.stdout or "").strip()
    if r.returncode == 0 and AGE_PREFIX in out:
        return out
    return None


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Transiently fetch the sops age key")
    ap.add_argument("--host", action="append", required=True)
    ap.add_argument("--user", default="fleet")
    ap.add_argument("--key", default="/home/debian/.ssh/id_fleet")
    ap.add_argument("--timeout", type=int, default=10)
    args = ap.parse_args(argv)

    for host in args.host:
        key = fetch(host, args.user, args.key, args.timeout)
        if key:
            sys.stdout.write(key + "\n")
            return 0
    print("fetch_age_key_from_mesh: no authority host returned the age key",
          file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
