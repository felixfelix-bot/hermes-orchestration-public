"""Hermetic tests for fleet_secret Phase-4 wrapping-token unwrap. No network."""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "fleet_secret_mod", ROOT / "scripts" / "fleet" / "fleet_secret.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


fs = _load()


class _Handler(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        type(self).seen.append((self.path, self.headers.get("X-Vault-Token"),
                                body))
        if self.path == "/v1/sys/wrapping/unwrap":
            self._json({"data": {"secret_id": "sid-from-wrap"}})
        elif self.path == "/v1/auth/approle/login":
            self._json({"auth": {"client_token": "tok-1"}})
        else:
            self._json({}, 204)


def _server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _prep(monkeypatch, srv):
    fs._APPROLE_CACHE.clear()
    _Handler.seen.clear()
    monkeypatch.setenv("OPENBAO_ADDR", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("HERMES_HOME", "/nonexistent-hermes-home")
    for k in ("OPENBAO_SECRET_ID", "OPENBAO_SECRET_ID_FILE"):
        monkeypatch.delenv(k, raising=False)


def test_login_uses_secret_id_when_present(monkeypatch):
    srv = _server()
    _prep(monkeypatch, srv)
    monkeypatch.setenv("OPENBAO_ROLE_ID", "role-1")
    monkeypatch.setenv("OPENBAO_SECRET_ID", "sid-1")
    monkeypatch.delenv("OPENBAO_WRAPPING_TOKEN", raising=False)
    tok = fs._login_approle()
    srv.shutdown()
    assert tok == "tok-1"
    paths = [p for p, _, _ in _Handler.seen]
    assert "/v1/sys/wrapping/unwrap" not in paths


def test_login_unwraps_wrapping_token_when_no_secret_id(monkeypatch):
    srv = _server()
    _prep(monkeypatch, srv)
    monkeypatch.setenv("OPENBAO_ROLE_ID", "role-1")
    monkeypatch.setenv("OPENBAO_WRAPPING_TOKEN", "wrap-1")
    tok = fs._login_approle()
    srv.shutdown()
    assert tok == "tok-1"
    unwrap = [s for s in _Handler.seen if s[0] == "/v1/sys/wrapping/unwrap"]
    assert unwrap and unwrap[0][1] == "wrap-1"
