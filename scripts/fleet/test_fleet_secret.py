#!/usr/bin/env python3
"""Tests for fleet_secret (ADR-014) — path mapping, no-disk output, token handling."""
from __future__ import annotations

import importlib.util
import json
import os
import ssl
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Hermetic import: fleet_secret loads ~/.hermes/openbao/env at import time, so a
# developer's live AppRole/CA config would otherwise leak into these assertions.
os.environ["HERMES_HOME"] = str(HERE / "__no_hermes_home__")
spec = importlib.util.spec_from_file_location("fleet_secret", HERE / "fleet_secret.py")
fs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fs)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def main():
    os.environ["FLEET_NODE"] = "n1"
    check("shared_path", fs._path("zai") == "secret/data/fleet/zai")
    check("node_path", fs._path("token", node=True) == "secret/data/nodes/n1/token")
    os.environ["OPENBAO_KV"] = "kv"
    check("kv_override", fs._path("x") == "kv/data/fleet/x")
    os.environ.pop("OPENBAO_KV", None)

    # token resolution
    os.environ.pop("OPENBAO_TOKEN", None)
    for var in ("OPENBAO_ROLE_ID", "OPENBAO_SECRET_ID",
                "OPENBAO_ROLE_ID_FILE", "OPENBAO_SECRET_ID_FILE"):
        os.environ.pop(var, None)
    os.environ["OPENBAO_TOKEN_FILE"] = "/nonexistent"
    check("no_token_raises", fs._token() == "")
    os.environ["OPENBAO_TOKEN"] = "abc"
    check("token_env", fs._token() == "abc")

    # get_secret with no token -> RuntimeError (not a crash)
    os.environ.pop("OPENBAO_TOKEN", None)
    try:
        fs.get_secret("x")
        check("no_token_errors", False)
    except RuntimeError:
        check("no_token_errors", True)

    # TLS: loopback HTTP uses no context; https uses one (CA override optional).
    os.environ.pop("OPENBAO_ADDR", None)
    check("ssl_ctx_none_for_http", fs._ssl_context() is None)
    os.environ["OPENBAO_ADDR"] = "https://127.0.0.1:8200"
    os.environ.pop("OPENBAO_CACERT", None)
    os.environ.pop("BAO_CACERT", None)
    check("ssl_ctx_https_default", isinstance(fs._ssl_context(), ssl.SSLContext))
    os.environ["OPENBAO_CACERT"] = "/tmp/mesh-ca.pem"
    check("cacert_override", fs._cacert() == "/tmp/mesh-ca.pem")
    os.environ.pop("OPENBAO_CACERT", None)
    os.environ["BAO_CACERT"] = "bao-ca.pem"
    check("cacert_bao_alias", fs._cacert() == "bao-ca.pem")
    os.environ.pop("BAO_CACERT", None)
    os.environ.pop("OPENBAO_ADDR", None)

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
