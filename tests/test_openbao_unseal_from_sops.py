"""Hermetic tests for scripts/fleet/openbao_unseal_from_sops.py (ADR-020).

No real OpenBao, no real sops: `_run` is monkeypatched for the decrypt path and a
local ThreadingHTTPServer stands in for the OpenBao HTTP API.
"""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "openbao_unseal_from_sops.py"

INIT_YAML = """\
unseal_keys_b64:
  - key-one
  - key-two
  - key-three
  - key-four
  - key-five
unseal_threshold: "3"
root_token: tok
"""


def _load():
    spec = importlib.util.spec_from_file_location("openbao_unseal", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


mod = _load()


class _State:
    sealed = True
    keys = []


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/sys/seal-status":
            self._send({"sealed": _State.sealed})
        else:
            self._send({})

    def do_PUT(self):
        n = int(self.headers.get("Content-Length", 0))
        data = json.loads(self.rfile.read(n) or b"{}")
        _State.keys.append(data.get("key"))
        if len(_State.keys) >= 3:
            _State.sealed = False
        self._send({"sealed": _State.sealed})


def _server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def _reset():
    _State.sealed = True
    _State.keys = []


def test_unseal_from_sops_env(monkeypatch):
    _reset()
    srv = _server()
    addr = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setattr(mod, "_run", lambda *a, **k: type(
        "R", (), {"returncode": 0, "stdout": INIT_YAML, "stderr": ""})())
    rc = mod.main(["--addr", addr, "--sops-file", "x", "--sops-bin", "sops"])
    srv.shutdown()
    assert rc == 0
    assert _State.sealed is False
    assert _State.keys[:3] == ["key-one", "key-two", "key-three"]


def test_check_reports_sealed(monkeypatch):
    _reset()
    srv = _server()
    addr = f"http://127.0.0.1:{srv.server_address[1]}"
    assert mod.main(["--addr", addr, "--check"]) == 1
    srv.shutdown()


def test_already_unsealed_is_ok():
    _reset()
    _State.sealed = False
    srv = _server()
    addr = f"http://127.0.0.1:{srv.server_address[1]}"
    assert mod.main(["--addr", addr]) == 0
    srv.shutdown()


def test_age_key_cmd_sets_sops_age_key(monkeypatch):
    monkeypatch.setattr(mod, "_run", lambda argv, env, timeout=30: type(
        "R", (), {"returncode": 0, "stdout": "AGE-SECRET-KEY-TEST\n", "stderr": ""})())
    ns = type("N", (), {"age_key_cmd": "fetch-age-key", "age_key_file": None})()
    env = mod._age_env(ns)
    assert env["SOPS_AGE_KEY"] == "AGE-SECRET-KEY-TEST"


def test_decrypt_init_raises_on_sops_failure(monkeypatch):
    monkeypatch.setattr(mod, "_run", lambda argv, env, timeout=30: type(
        "R", (), {"returncode": 1, "stdout": "", "stderr": "boom"})())
    ns = type("N", (), {"sops_bin": "sops", "sops_file": "x",
                        "age_key_cmd": None, "age_key_file": None})()
    try:
        mod.decrypt_init(ns)
    except RuntimeError:
        return
    raise AssertionError("expected RuntimeError")
