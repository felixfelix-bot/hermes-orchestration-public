#!/usr/bin/env python3
"""openbao_approle_bootstrap.py — provision per-node OpenBao AppRoles (ADR-020).

Runs on the OpenBao host with a root token. For every node it creates:

* an ACL policy ``fleet-node-<node>``: read on ``secret/data/nodes/<node>/*``
  **plus only the EXACT fleet paths the node is granted** (no ``fleet/*``
  wildcard — one compromised node must not read every fleet secret), and
* an AppRole ``fleet-node-<node>`` bound to that policy (short token TTL, and a
  bounded ``secret_id_ttl``), then mints one ``secret_id``.

It prints ``{"nodes": {<node>: {"role_id": ..., "secret_id": ...}}}`` on stdout
for the operator to sops-encrypt into
``state/sops/openbao-approle.enc.yaml``; the secret_ids are then delivered to
nodes by the bunker, and nodes log in via ``fleet_secret.py``.

Usage:
  openbao_approle_bootstrap.py --nodes node-a,node-b \
      --node-fleet node-a=providers --node-fleet node-b=providers,env-master
  openbao_approle_bootstrap.py --nodes <all> --fleet providers   # same grants

"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_ADDR = "http://127.0.0.1:8200"


def _addr() -> str:
    return os.environ.get("OPENBAO_ADDR", DEFAULT_ADDR).rstrip("/")


def _req(method: str, path: str, token: str, data: dict | None = None,
         ok: tuple[int, ...] = (200, 204)) -> dict:
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(f"{_addr()}/v1/{path.lstrip('/')}", data=body,
                                 method=method)
    req.add_header("X-Vault-Token", token)
    if body:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            if r.status not in ok and r.status >= 300:
                raise RuntimeError(f"{method} {path} -> {r.status}")
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code in ok:
            return {}
        raise


def policy_hcl(node: str, kv: str = "secret",
               fleet_paths=()) -> str:
    """Least-privilege ACL: the node path, plus the EXACT fleet paths it needs.

    A wildcard ``fleet/*`` read is deliberately NOT granted by default: one
    compromised node must not be able to read every fleet secret (provider
    keys, Matrix, the nostr nsec, the sudo master, ...). Pass the logical
    secret names the node actually consumes, e.g. ``("providers",)``.
    """
    lines = [f'path "{kv}/data/nodes/{node}/*" {{ capabilities = ["read"] }}']
    for raw in fleet_paths:
        name = str(raw).strip().lstrip("/")
        if not name:
            continue
        lines.append(f'path "{kv}/data/fleet/{name}" {{ capabilities = ["read"] }}')
    return "\n".join(lines) + "\n"


def ensure_approle_auth(token: str) -> None:
    mounts = _req("GET", "sys/auth", token).get("data") or {}
    if not any(m.get("type") == "approle" for m in mounts.values()):
        _req("POST", "sys/auth/approle", token, {"type": "approle"})


def provision_node(token: str, node: str, kv: str = "secret",
                   fleet_paths=(), token_ttl: str = "1h",
                   token_max_ttl: str = "4h", secret_id_ttl: str = "24h",
                   secret_id_num_uses: int = 0) -> dict:
    role = f"fleet-node-{node}"
    _req("PUT", f"sys/policies/acl/{role}", token,
         {"policy": policy_hcl(node, kv, fleet_paths)})
    _req("POST", f"auth/approle/role/{role}", token, {
        "token_policies": role,
        "token_ttl": token_ttl,
        "token_max_ttl": token_max_ttl,
        "secret_id_ttl": secret_id_ttl,
        "secret_id_num_uses": secret_id_num_uses,
    })
    role_id = (_req("GET", f"auth/approle/role/{role}/role-id", token)
               .get("data") or {}).get("role_id", "")
    secret_id = (_req("POST", f"auth/approle/role/{role}/secret-id", token)
                 .get("data") or {}).get("secret_id", "")
    if not (role_id and secret_id):
        raise RuntimeError(f"failed to mint AppRole credentials for {node}")
    return {"role_id": role_id, "secret_id": secret_id}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--nodes", required=True,
                    help="comma-separated node names (fleet_node values)")
    ap.add_argument("--kv", default=os.environ.get("OPENBAO_KV", "secret"))
    ap.add_argument("--token", default=os.environ.get("OPENBAO_TOKEN", ""))
    ap.add_argument("--fleet", default="",
                    help="comma-separated fleet secret names granted to EVERY "
                         "node (exact paths, no wildcard). Prefer --node-fleet.")
    ap.add_argument("--node-fleet", action="append", default=[],
                    help="per-node grant: <node>=<path1,path2,...> (repeatable); "
                         "overrides --fleet for that node")
    ap.add_argument("--secret-id-ttl", default="24h",
                    help="bound the secret_id lifetime (default 24h; 0=never)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    token = args.token or _openbao_root_token()
    if not token:
        print("openbao_approle_bootstrap: no root token "
              "(OPENBAO_TOKEN/OPENBAO_TOKEN_FILE)", file=sys.stderr)
        return 1

    common_fleet = tuple(p.strip() for p in args.fleet.split(",") if p.strip())
    node_fleet: dict = {}
    for spec in args.node_fleet:
        if "=" not in spec:
            print(f"bad --node-fleet (expected node=paths): {spec}",
                  file=sys.stderr)
            return 2
        n, _, paths = spec.partition("=")
        node_fleet[n.strip()] = tuple(p.strip() for p in paths.split(",")
                                      if p.strip())

    ensure_approle_auth(token)
    out = {"nodes": {}}
    for node in [n.strip() for n in args.nodes.split(",") if n.strip()]:
        paths = node_fleet.get(node, common_fleet)
        out["nodes"][node] = provision_node(
            token, node, args.kv, paths, secret_id_ttl=args.secret_id_ttl)

    if args.json:
        print(json.dumps(out, indent=1))
    else:
        print(json.dumps(out))
    return 0


def _openbao_root_token() -> str:
    tok = os.environ.get("OPENBAO_TOKEN", "").strip()
    if tok:
        return tok
    tf = os.environ.get("OPENBAO_TOKEN_FILE", "")
    if tf and os.path.isfile(tf):
        return open(tf).read().strip()
    return ""


if __name__ == "__main__":
    raise SystemExit(main())
