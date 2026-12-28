"""Experiments for the public-edge reachability canary."""
from __future__ import annotations

import importlib.util
import json
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/public_edge_canary.py"

spec = importlib.util.spec_from_file_location("public_edge_canary", SCRIPT)
pec = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(pec)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path == "/ok":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(503)
            self.end_headers()

    def log_message(self, *args):
        return


def _server():
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, httpd.server_address[1]


def _closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_probe_http_success_records_hops():
    httpd, port = _server()
    try:
        res = pec.probe_target(f"http://127.0.0.1:{port}/ok", timeout=2)
    finally:
        httpd.shutdown()
    assert res["dns_ok"] is True
    assert res["tcp_ok"] is True
    assert res["tls_ok"] is True  # http scheme has no TLS hop
    assert res["http_ok"] is True
    assert res["http_code"] == 200
    assert res["ok"] is True
    assert res["latency_ms"] >= 0


def test_probe_tcp_failure_is_fail_soft_and_structured():
    res = pec.probe_target(f"http://127.0.0.1:{_closed_port()}/ok", timeout=0.5)
    assert res["dns_ok"] is True
    assert res["tcp_ok"] is False
    assert res["ok"] is False
    assert "tcp:" in res["error"]


def test_probe_http_error_status_is_not_ok():
    httpd, port = _server()
    try:
        res = pec.probe_target(f"http://127.0.0.1:{port}/fail", timeout=2)
    finally:
        httpd.shutdown()
    assert res["tcp_ok"] is True
    assert res["http_code"] == 503
    assert res["http_ok"] is False
    assert res["ok"] is False


def test_probe_invalid_url_never_raises():
    res = pec.probe_target("not-a-url", timeout=0.2)
    assert res["ok"] is False


def test_evaluate_prefers_working_fallback_when_primary_down():
    httpd, port = _server()
    try:
        state = pec.evaluate(
            "t14",
            [
                ("direct", f"http://127.0.0.1:{_closed_port()}/ok"),
                ("fallback", f"http://127.0.0.1:{port}/ok"),
            ],
            timeout=1,
            now=1234,
        )
    finally:
        httpd.shutdown()
    assert state["ok"] is True
    assert state["primary"] == "direct"
    assert state["preferred_target"] == "fallback"
    assert state["preferred_url"].endswith("/ok")
    assert state["reason"] == "fallback_selected:fallback"
    assert state["targets"]["direct"]["ok"] is False
    assert state["targets"]["fallback"]["ok"] is True


def test_evaluate_all_failed_state():
    state = pec.evaluate(
        "t14",
        [("direct", f"http://127.0.0.1:{_closed_port()}/")],
        timeout=0.3,
        now=1,
    )
    assert state["ok"] is False
    assert state["preferred_target"] == ""
    assert state["preferred_url"] == ""
    assert state["reason"] == "all_targets_failed"


def test_render_metrics_and_write_outputs(tmp_path):
    httpd, port = _server()
    try:
        state = pec.evaluate(
            "node-f",
            [
                ("direct", f"http://127.0.0.1:{_closed_port()}/"),
                ("fallback", f"http://127.0.0.1:{port}/ok"),
            ],
            timeout=0.5,
            now=42,
        )
    finally:
        httpd.shutdown()
    text = pec.render_metrics(state)
    assert 'hermes_public_edge_canary_ok{node="node-f",target="direct"} 0' in text
    assert 'hermes_public_edge_canary_ok{node="node-f",target="fallback"} 1' in text
    assert 'hop="tcp"' in text and 'hop="http"' in text
    assert 'hermes_public_edge_canary_preferred_ok{node="node-f"} 1' in text
    assert 'hermes_public_edge_canary_preferred_target{node="node-f",target="fallback"} 1' in text

    files = pec.write_outputs(state, tmp_path)
    for path in files.values():
        assert Path(path).is_file()
    route = json.loads(Path(files["route_json"]).read_text())
    assert route["preferred_target"] == "fallback"
    assert route["ok"] is True
    assert route["reason"] == "fallback_selected:fallback"
    assert json.loads(Path(files["canary_json"]).read_text())["node"] == "node-f"
    assert "canary_ok" in Path(files["canary_prom"]).read_text()


def test_cli_json_exit_codes_no_network(tmp_path):
    httpd, port = _server()
    try:
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--node",
                "t14",
                "--target",
                f"direct=http://127.0.0.1:{port}/ok",
                "--json",
                "--no-write",
            ],
            text=True,
            capture_output=True,
            timeout=30,
        )
    finally:
        httpd.shutdown()
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True and data["preferred_target"] == "direct"

    fail = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--node",
            "t14",
            "--target",
            f"direct=http://127.0.0.1:{_closed_port()}/",
            "--json",
            "--no-write",
        ],
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert fail.returncode == 1
    assert json.loads(fail.stdout)["ok"] is False


def test_bond_dashboard_uses_route_fallback_and_errors_cleanly(tmp_path):
    bot = tmp_path / "bot"
    bot.mkdir()
    (bot / "public_edge_route.json").write_text(json.dumps({
        "ok": True,
        "preferred_url": "http://127.0.0.1:13001/api/dashboards/uid/hermes-fleet-health",
        "reason": "fallback_selected:fallback",
    }))
    script = ROOT / "scripts/fleet/bond_dashboard.sh"
    ok = subprocess.run(
        ["bash", str(script)], text=True, capture_output=True,
        env={**__import__("os").environ, "HERMES_BOT_DIR": str(bot)},
    )
    assert ok.returncode == 0, ok.stderr
    assert "http://127.0.0.1:13001/d/hermes-fleet-health/hermes-fleet-health" in ok.stdout
    assert "fallback_selected" in ok.stderr

    (bot / "public_edge_route.json").write_text(json.dumps({"ok": False, "reason": "all_targets_failed"}))
    bad = subprocess.run(
        ["bash", str(script)], text=True, capture_output=True,
        env={**__import__("os").environ, "HERMES_BOT_DIR": str(bot)},
    )
    assert bad.returncode == 1
    assert "ssh -N -L 3000:127.0.0.1:3000 node-c" in bad.stderr


def test_relay_forwards_with_host_header(tmp_path):
    import importlib.util
    import time

    upstream = _server()
    # upstream handler checks Host header by echoing path; use custom server below.
    httpd, up_port = upstream
    httpd.shutdown()

    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen["host"] = self.headers.get("Host")
            seen["path"] = self.path
            body = b"relayed-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    up = HTTPServer(("127.0.0.1", 0), H)
    import threading
    threading.Thread(target=up.serve_forever, daemon=True).start()
    up_port = up.server_address[1]
    spec2 = importlib.util.spec_from_file_location(
        "public_edge_relay", ROOT / "scripts/fleet/public_edge_relay.py")
    rel = importlib.util.module_from_spec(spec2)
    assert spec2 and spec2.loader
    spec2.loader.exec_module(rel)
    # Pick a free local port and start relay in a thread.
    rl = HTTPServer(("127.0.0.1", 0), rel.make_handler(f"http://127.0.0.1:{up_port}", "bond.orangesync.tech"))
    relay_port = rl.server_address[1]
    threading.Thread(target=rl.serve_forever, daemon=True).start()
    try:
        res = pec.probe_target(f"http://127.0.0.1:{relay_port}/api/test", timeout=2)
    finally:
        rl.shutdown()
        up.shutdown()
    assert res["ok"] is True
    assert res["http_code"] == 200
    assert seen == {"host": "bond.orangesync.tech", "path": "/api/test"}


def test_relay_forwards_post_body_and_content_type():
    import importlib.util
    import threading

    seen = {}

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            seen["body"] = self.rfile.read(n).decode()
            seen["ctype"] = self.headers.get("Content-Type")
            seen["host"] = self.headers.get("Host")
            body = b'{"ok":true,"queries":1}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    up = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    up_port = up.server_address[1]
    spec2 = importlib.util.spec_from_file_location(
        "public_edge_relay_post", ROOT / "scripts/fleet/public_edge_relay.py")
    rel = importlib.util.module_from_spec(spec2)
    assert spec2 and spec2.loader
    spec2.loader.exec_module(rel)
    rl = HTTPServer(("127.0.0.1", 0), rel.make_handler(f"http://127.0.0.1:{up_port}", "bond.orangesync.tech"))
    relay_port = rl.server_address[1]
    threading.Thread(target=rl.serve_forever, daemon=True).start()
    try:
        import urllib.request
        payload = b'{"queries":[{"expr":"up"}]}'
        req = urllib.request.Request(
            f"http://127.0.0.1:{relay_port}/api/ds/query", data=payload,
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=5) as resp:
            out = resp.read().decode()
            status = resp.status
    finally:
        rl.shutdown()
        up.shutdown()
    assert status == 200
    assert out == '{"ok":true,"queries":1}'
    assert seen == {
        "body": payload.decode(),
        "ctype": "application/json",
        "host": "bond.orangesync.tech",
    }
