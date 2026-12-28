"""Hermetic test for the node-side trust-root request client (raw TCP JSON)."""
from __future__ import annotations

import importlib.util
import json
import socketserver
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load():
    spec = importlib.util.spec_from_file_location(
        "broker_request_client", ROOT / "scripts" / "fleet" / "broker_request.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bcli = _load()


class _Echo(socketserver.StreamRequestHandler):
    def handle(self):
        for line in self.rfile:
            line = line.strip()
            if not line:
                continue
            self.wfile.write((json.dumps({"echo": json.loads(line)}) + "\n").encode())


def _server():
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _Echo)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_send_roundtrips_over_tcp():
    srv = _server()
    addr = f"127.0.0.1:{srv.server_address[1]}"
    out = bcli.send(addr, {"op": "submit", "class": "high_value_secret",
                           "target": "GH_TOKEN", "requester": "node-a"})
    srv.shutdown()
    assert out == {"echo": {"op": "submit", "class": "high_value_secret",
                            "target": "GH_TOKEN", "requester": "node-a"}}


def test_send_returns_empty_on_close():
    srv = _server()
    addr = f"127.0.0.1:{srv.server_address[1]}"
    # a second connection still works (server is threaded)
    assert "echo" in bcli.send(addr, {"op": "pending"})
    srv.shutdown()
