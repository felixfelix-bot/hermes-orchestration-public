#!/usr/bin/env python3
"""login_credentials_init.py — generate/replace the sops login authority.

Produces `state/sops/logins.enc.yaml` (PLAN-secret-authority-local, workstream E):

  nodes:
    <node>:
      tier: local|vps
      user_password: ...
      root_password: ...
      user_salt: ...
      root_salt: ...

Local (physically-held) nodes share one operator-set password; VPS (public-IP)
nodes get independent 32-char random passwords. Salts are stable so the applying
role is idempotent. Plaintext is staged in tmpfs and shredded; only ciphertext
is written.

Usage:
  LOCAL_LOGIN_PASSWORD='...' login_credentials_init.py \
      --local node-a node-b node-e node-f node-g \
      --vps node-c node-d --out state/sops/logins.enc.yaml
"""
from __future__ import annotations

import argparse
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

SOPS = os.environ.get("SOPS_BIN", "/usr/local/bin/sops")
SHM = "/dev/shm"
LOCAL_NODES = ["node-a", "node-b", "node-e", "node-f", "node-g"]
VPS_NODES = ["node-c", "node-d"]


def _random_password() -> str:
    # ~32 chars, URL-safe (no shell-hostile characters, no spaces)
    return secrets.token_urlsafe(24)


def _salt() -> str:
    return secrets.token_urlsafe(12)[:12]


def build(local_pw: str, local_nodes: list[str], vps_nodes: list[str]) -> dict:
    nodes = {}
    for n in local_nodes:
        nodes[n] = {
            "tier": "local",
            "user_password": local_pw,
            "root_password": local_pw,
            "user_salt": _salt(),
            "root_salt": _salt(),
        }
    for n in vps_nodes:
        nodes[n] = {
            "tier": "vps",
            "user_password": _random_password(),
            "root_password": _random_password(),
            "user_salt": _salt(),
            "root_salt": _salt(),
        }
    return {"nodes": nodes}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--local", nargs="*", default=LOCAL_NODES)
    ap.add_argument("--vps", nargs="*", default=VPS_NODES)
    ap.add_argument("--out", default="state/sops/logins.enc.yaml")
    args = ap.parse_args(argv)

    local_pw = os.environ.get("LOCAL_LOGIN_PASSWORD", "")
    if not local_pw:
        print("ERROR: set LOCAL_LOGIN_PASSWORD (not in argv)", file=sys.stderr)
        return 2

    data = build(local_pw, args.local, args.vps)
    import yaml  # noqa: PLC0415
    payload = yaml.safe_dump(data, sort_keys=True)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix="login-cred-", dir=SHM, suffix=".yaml")
        with os.fdopen(fd, "w") as fh:
            fh.write(payload)
        subprocess.run(
            [SOPS, "--encrypt", "--input-type", "yaml", "--output-type", "yaml",
             "--filename-override", str(out), "--output", str(out), tmp],
            check=True, capture_output=True, text=True, timeout=60)
    finally:
        if tmp and os.path.exists(tmp):
            try:
                with open(tmp, "wb") as fh:
                    fh.write(b"\0" * os.path.getsize(tmp))
            except OSError:
                pass
            os.unlink(tmp)

    print(f"wrote {out}: local={len(args.local)} vps={len(args.vps)} "
          f"(vps passwords 32-char random; salts stable)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
