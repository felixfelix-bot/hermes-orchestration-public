#!/usr/bin/env python3
"""rotate_keepass_master.py — re-key the retained operator copy, store its new
master in the authority, and drop the exposed `keepass_master`.

PLAN-keepass-retirement, Phase 5. The operator copy is kept but was encrypted
with the git-exposed master, so it is re-keyed to a fresh random master that
lives only in the authority. The old `keepass_master` is then removed from
`secret/fleet/env-master` (all fleet kdbx are gone).

Values are never printed.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import urllib.request
from pathlib import Path

HOME = Path.home()
REPO = HOME / "hermes-orchestration"
AGE = str(HOME / ".hermes/keys/fleet-age.key")
OPCOPY = HOME / "backups/keepass-operator/openrouter-2026-09-27-for-operator.kdbx"
ADDR = os.environ.get("BAO_ADDR", "http://[fd00:db8::1]:8200")


def sops_get(path: Path, field: str) -> str:
    env = dict(os.environ, SOPS_AGE_KEY_FILE=AGE)
    out = subprocess.run(["sops", "-d", str(path)], env=env, capture_output=True,
                         text=True, check=True).stdout
    import yaml
    return (yaml.safe_load(out) or {}).get(field, "")


def api(method, path, token, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ADDR.rstrip("/") + path, data=data, method=method)
    req.add_header("X-Vault-Token", token)
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
        raw = r.read().decode()
        return json.loads(raw) if raw else {}


def data_of(resp):
    return resp.get("data", {}).get("data", {}) if isinstance(resp, dict) else {}


def main() -> int:
    token = sops_get(REPO / "state/sops/secrets.enc.yaml", "root_token")
    old = sops_get(REPO / "state/sops/env-master.enc.yaml", "keepass_master")
    new = secrets.token_urlsafe(24)

    # 1. re-key the operator copy
    r = subprocess.run(["keepassxc-cli", "db-edit", "--set-password", "-q", str(OPCOPY)],
                       input=f"{old}\n{new}\n{new}\n", capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        print("db-edit failed:", (r.stderr or "")[:200])
        return 1
    # verify new master opens it
    chk = subprocess.run(["keepassxc-cli", "ls", "-q", str(OPCOPY)],
                         input=f"{new}\n", capture_output=True, text=True, timeout=30)
    if chk.returncode != 0:
        print("verification failed: new master does not open the copy")
        return 1
    print("operator copy re-keyed and verified")

    # 2. store the new master in the authority
    kp = data_of(api("GET", "/v1/secret/data/fleet/keepass", token))
    kp["operator_master"] = new
    api("POST", "/v1/secret/data/fleet/keepass", token, {"data": kp})
    print("stored secret/fleet/keepass.operator_master")

    # 3. drop the exposed keepass_master from env-master
    em = data_of(api("GET", "/v1/secret/data/fleet/env-master", token))
    removed = em.pop("keepass_master", None)
    api("POST", "/v1/secret/data/fleet/env-master", token, {"data": em})
    print("removed keepass_master from env-master:", removed is not None)
    print("remaining env-master fields:", sorted(em))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
