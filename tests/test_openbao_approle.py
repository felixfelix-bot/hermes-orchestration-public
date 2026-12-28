"""Hermetic tests for OpenBao AppRole auth (ADR-020 / D-170).

A local HTTP server stands in for OpenBao; no network, no real Vault.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


fs = _load("fleet_secret_approle", "scripts/fleet/fleet_secret.py")
bs = _load("openbao_approle_bootstrap", "scripts/fleet/openbao_approle_bootstrap.py")


class _Handler(BaseHTTPRequestHandler):
    login_count = 0
    requests: list = []

    def log_message(self, *a):
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/sys/auth":
            self._json({"data": {}})
        elif self.path.endswith("/role-id"):
            self._json({"data": {"role_id": "role-1"}})
        elif self.path.startswith("/v1/secret/data/fleet/"):
            self._json({"data": {"data": {"value": "bar"}}})
        else:
            self._json({})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        type(self).requests.append(("POST", self.path, body))
        if self.path == "/v1/auth/approle/login":
            type(self).login_count += 1
            self._json({"auth": {"client_token": "tok-approle"}})
        elif self.path.endswith("/secret-id"):
            self._json({"data": {"secret_id": "secret-1"}})
        else:
            self._json({})

    def do_PUT(self):
        n = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(n)
        type(self).requests.append(("PUT", self.path, body))
        self._json({}, code=204)


def _server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_fleet_secret_logs_in_with_approle(monkeypatch):
    srv = _server()
    monkeypatch.setenv("OPENBAO_ADDR", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("OPENBAO_ROLE_ID", "role-1")
    monkeypatch.setenv("OPENBAO_SECRET_ID", "secret-1")
    monkeypatch.delenv("OPENBAO_TOKEN", raising=False)
    fs._APPROLE_CACHE.clear()
    assert fs.get_secret("foo") == {"value": "bar"}
    srv.shutdown()


def test_fleet_secret_rejects_without_token_or_approle(monkeypatch):
    for v in ("OPENBAO_TOKEN", "OPENBAO_ROLE_ID", "OPENBAO_SECRET_ID",
              "OPENBAO_TOKEN_FILE"):
        monkeypatch.delenv(v, raising=False)
    fs._APPROLE_CACHE.clear()
    try:
        fs.get_secret("foo")
    except RuntimeError:
        return
    raise AssertionError("expected RuntimeError without credentials")


def test_bootstrap_provisions_a_node(monkeypatch):
    srv = _server()
    monkeypatch.setenv("OPENBAO_ADDR", f"http://127.0.0.1:{srv.server_address[1]}")
    creds = bs.provision_node("root-token", "node-a")
    srv.shutdown()
    assert creds == {"role_id": "role-1", "secret_id": "secret-1"}


def test_policy_hcl_grants_only_the_node_path_by_default():
    hcl = bs.policy_hcl("node-a")
    assert 'secret/data/nodes/node-a/*' in hcl
    # Least privilege: no fleet-wide read unless explicitly granted.
    assert "secret/data/fleet/*" not in hcl
    assert "secret/data/fleet/" not in hcl


def test_policy_hcl_grants_explicit_fleet_paths_exactly():
    hcl = bs.policy_hcl("node-a", fleet_paths=("providers", "/env-master"))
    assert 'path "secret/data/fleet/providers" ' in hcl
    assert 'path "secret/data/fleet/env-master" ' in hcl
    # Exact paths, never a wildcard.
    assert "secret/data/fleet/*" not in hcl


def test_provision_node_requests_least_privilege_and_bounded_ttl(monkeypatch):
    srv = _server()
    monkeypatch.setenv("OPENBAO_ADDR", f"http://127.0.0.1:{srv.server_address[1]}")
    _Handler.requests.clear()
    bs.provision_node("root-token", "node-a", fleet_paths=("providers",),
                      secret_id_ttl="24h")
    srv.shutdown()

    bodies = b" ".join(b for _, _, b in _Handler.requests)
    assert b'secret/data/fleet/providers' in bodies
    assert b'secret/data/fleet/*' not in bodies
    # The AppRole role carries a bounded secret_id_ttl, not "0" (never expires).
    role_bodies = [b for m, p, b in _Handler.requests
                   if p.endswith("/auth/approle/role/fleet-node-node-a")]
    assert role_bodies, "role was not provisioned"
    assert b'"secret_id_ttl": "24h"' in role_bodies[-1]
