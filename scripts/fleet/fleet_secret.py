#!/usr/bin/env python3
"""fleet_secret.py — fetch a secret from OpenBao into the current environment.

ADR-014: secrets are delivered **in-memory**. This helper never writes a secret
to disk; it either prints a single field (for command substitution) or emits
shell ``export`` lines for eval. The OpenBao token comes from ``OPENBAO_TOKEN``
(or the file named by ``OPENBAO_TOKEN_FILE``), typically delivered by the NIP-46
bunker at service start.

Usage:
  fleet_secret.py get   <name> [--field value] [--node]   # print one value
  fleet_secret.py export <name> --prefix ZAI_ [--node]     # print export lines
  fleet_secret.py list                                     # list fleet secret keys
  fleet_secret.py health

Auth: OPENBAO_TOKEN (env) or OPENBAO_TOKEN_FILE; otherwise AppRole login
with OPENBAO_ROLE_ID/OPENBAO_SECRET_ID (+ *_FILE variants) per ADR-020.
Address: OPENBAO_ADDR (default http://127.0.0.1:8200). KV v2 mount:
OPENBAO_KV (default "secret").
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_ADDR = "http://127.0.0.1:8200"
DEFAULT_KV = "secret"


def _load_openbao_node_env() -> None:
    """Fill OPENBAO_* from ~/.hermes/openbao/env (role 72) if unset.

    Lets any consumer call fleet_secret without sourcing the env file first.
    Role 72 writes ``export OPENBAO_ADDR=...`` / ``*_FILE=...`` lines.
    """
    p = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "openbao" / "env"
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_openbao_node_env()


def _secret_env(name: str) -> str:
    """Read NAME or the file named by NAME_FILE (the fleet file convention)."""
    v = os.environ.get(name, "").strip()
    if v:
        return v
    f = os.environ.get(f"{name}_FILE", "")
    if f and os.path.isfile(f):
        return open(f).read().strip()
    return ""


_APPROLE_CACHE: dict[str, str] = {}


def _unwrap_secret_id() -> str:
    """Phase 4: recover a secret_id from a single-use wrapping token.

    A node may be handed a response-wrapping token (the trust root mints these
    via ``openbao_approle_bootstrap.py --wrap-ttl``) instead of a standing
    plaintext secret_id. Unwrapping CONSUMES the token, so this is one-shot;
    delivery of a fresh wrapping token is the trust root's job.
    """
    wt = _secret_env("OPENBAO_WRAPPING_TOKEN")
    if not wt:
        return ""
    try:
        resp = _request("POST", "sys/wrapping/unwrap", wt)
    except Exception:  # already used, expired, or unreachable
        return ""
    return ((resp.get("data") or {}).get("secret_id") or "").strip()


def _login_approle() -> str:
    """Log in with the node's AppRole and return a short-TTL client token.

    ADR-020: nodes hold a per-node role_id and either a secret_id or a
    single-use wrapping token (Phase 4), never a long-lived root token.
    """
    if "token" in _APPROLE_CACHE:
        return _APPROLE_CACHE["token"]
    role_id = _secret_env("OPENBAO_ROLE_ID")
    secret_id = _secret_env("OPENBAO_SECRET_ID")
    if not secret_id:
        secret_id = _unwrap_secret_id()
    if not (role_id and secret_id):
        return ""
    resp = _request("POST", "auth/approle/login", "",
                    {"role_id": role_id, "secret_id": secret_id})
    tok = ((resp.get("auth") or {}).get("client_token") or "").strip()
    if tok:
        _APPROLE_CACHE["token"] = tok
    return tok


def _token() -> str:
    tok = _secret_env("OPENBAO_TOKEN")
    if tok:
        return tok
    return _login_approle()


def _addr() -> str:
    return os.environ.get("OPENBAO_ADDR", DEFAULT_ADDR).rstrip("/")


def _cacert() -> str:
    """CA bundle for the private OpenBao mesh certificate, if one is set."""
    return (_secret_env("OPENBAO_CACERT") or _secret_env("BAO_CACERT")).strip()


def _ssl_context() -> ssl.SSLContext | None:
    """TLS context for https OpenBao; None for loopback HTTP.

    A private CA is not in the system store, so OPENBAO_CACERT (or BAO_CACERT)
    must be set when OPENBAO_ADDR is https. With no override, the default trust
    store is used, which is correct for a publicly trusted certificate.
    """
    if not _addr().startswith("https://"):
        return None
    ca = _cacert()
    return ssl.create_default_context(cafile=ca or None)


def _kv() -> str:
    return os.environ.get("OPENBAO_KV", DEFAULT_KV).strip("/")


def _path(name: str, node: bool = False) -> str:
    """Map a logical name to a KV-v2 data path (node-scoped or shared)."""
    if node:
        n = os.environ.get("FLEET_NODE", "")
        return f"{_kv()}/data/nodes/{n}/{name.lstrip('/')}"
    return f"{_kv()}/data/fleet/{name.lstrip('/')}"


def _request(method: str, path: str, token: str, data: dict | None = None) -> dict:
    url = f"{_addr()}/v1/{path.lstrip('/')}"
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("X-Vault-Token", token)
    if body:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=8, context=_ssl_context()) as r:
        return json.loads(r.read() or b"{}")


def get_secret(name: str, node: bool = False) -> dict:
    tok = _token()
    if not tok:
        raise RuntimeError("no OpenBao token (set OPENBAO_TOKEN / OPENBAO_TOKEN_FILE)")
    resp = _request("GET", _path(name, node), tok)
    data = (resp.get("data") or {}).get("data")
    if not isinstance(data, dict):
        raise RuntimeError(f"secret not found: {name}")
    return data


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("get")
    g.add_argument("name")
    g.add_argument("--field", default=None)
    g.add_argument("--node", action="store_true")
    e = sub.add_parser("export")
    e.add_argument("name")
    e.add_argument("--prefix", default="")
    e.add_argument("--node", action="store_true")
    sub.add_parser("health")
    sub.add_parser("list")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "get":
            data = get_secret(args.name, args.node)
            if args.field:
                print(data.get(args.field, ""))
            else:
                json.dump(data, sys.stdout)
                print()
            return 0
        if args.cmd == "export":
            data = get_secret(args.name, args.node)
            for k, v in data.items():
                key = f"{args.prefix}{k}".upper().replace("-", "_")
                # shell-quote the value
                print(f"export {key}={json.dumps(str(v))}")
            return 0
        if args.cmd == "health":
            with urllib.request.urlopen(
                f"{_addr()}/v1/sys/health", timeout=5, context=_ssl_context()
            ) as r:
                print("ok" if r.status < 300 else f"status={r.status}")
            return 0
        if args.cmd == "list":
            tok = _token()
            resp = _request("LIST", f"{_kv()}/metadata/fleet", tok)
            for k in (resp.get("data") or {}).get("keys", []):
                print(k)
            return 0
    except (urllib.error.URLError, RuntimeError, ValueError) as exc:
        print(f"fleet_secret: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
