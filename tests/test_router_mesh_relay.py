"""router_mesh_relay.py — the authenticated mesh seam (audit 2026-12-04 C2/H3).

The decisive test is `test_serve_mode_blocks_an_unauthenticated_mesh_peer_end_to_end`:
a real stub router on loopback behind the relay in serve mode, dialled from a
non-loopback address. Before this change that same shape (socat) answered 200.

Also pinned, because each is a way the fix could look right and be wrong:
  * inject mode REFUSES to bind a routable address (it attaches the credential);
  * inject mode actually adds the token (a serve-mode relay in front must accept);
  * /health never needs the secret, and cannot be used as a write path;
  * the fleet token never reaches the upstream (it is not a provider credential);
  * loopback-trust headers are stripped from mesh callers (no self-classifying
    as internal, no forcing a review-family route);
  * chunked/streaming responses survive the relay (LLM SSE).
"""
from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELAY = ROOT / "scripts" / "fleet" / "router_mesh_relay.py"
TOKEN = "relay-integration-token"


def _nonloopback_v4() -> str | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        finally:
            s.close()
        return ip if ip and not ip.startswith("127.") else None
    except OSError:
        return None


class StubRouter(http.server.BaseHTTPRequestHandler):
    """Records what reached the router, so we can assert on header hygiene."""
    protocol_version = "HTTP/1.1"
    seen: list[dict] = []
    stream = False

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/health":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            for i in range(3):
                self.wfile.write(b"data: chunk%d\n\n" % i)
                self.wfile.flush()
            return
        StubRouter.seen.append({k.lower(): v for k, v in self.headers.items()})
        body = json.dumps({"who": "stub", "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET


class StubEcho(http.server.BaseHTTPRequestHandler):
    """Echoes the request body back, so a relay body-framing bug is visible."""
    protocol_version = "HTTP/1.1"
    seen_bodies: list[bytes] = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        te = (self.headers.get("Transfer-Encoding", "") or "").lower()
        if "chunked" in te:
            body = b""
            while True:
                line = self.rfile.readline(65537)
                size = int(line.split(b";", 1)[0].strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline(65537)
                    break
                body += self.rfile.read(size)
                self.rfile.read(2)
        else:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        StubEcho.seen_bodies.append(body)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def echo_port():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubEcho)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    yield port
    srv.shutdown()
    srv.server_close()


@pytest.fixture(scope="module")
def stub_port():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubRouter)
    srv.daemon_threads = True
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    yield port
    srv.shutdown()
    srv.server_close()


def _start_relay(tmp_path: Path, *args: str, token: str | None = TOKEN) -> subprocess.Popen:
    env = dict(os.environ)
    env.pop("DISPATCH_GATE_PROXY_TOKEN", None)
    if token is not None:
        tok = tmp_path / "router_token"
        tok.write_text(token + "\n")
        env["ROUTER_RELAY_TOKEN_FILE"] = str(tok)
    else:
        env["ROUTER_RELAY_TOKEN_FILE"] = str(tmp_path / "absent_token")
    proc = subprocess.Popen([sys.executable, str(RELAY), *args], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc


def _wait_listening(port: int, host: str = "127.0.0.1", timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"relay never listened on {host}:{port}")


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _req(host: str, port: int, path: str, headers: dict | None = None,
         method: str = "GET", timeout: float = 15) -> tuple[int, bytes]:
    req = urllib.request.Request(f"http://{host}:{port}{path}",
                                 headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


# ── serve mode: the mesh edge ───────────────────────────────────────────────

def test_serve_mode_blocks_an_unauthenticated_mesh_peer_end_to_end(tmp_path, stub_port):
    """THE regression test for C2.

    A non-loopback caller with no credential must be refused, even though the
    relay's own upstream connection is loopback. socat answered 200 here.
    """
    ip = _nonloopback_v4()
    if not ip:
        pytest.skip("no non-loopback IPv4")
    port = _free_port()
    proc = _start_relay(tmp_path, "--mode", "serve", "--listen", "::",
                        "--upstream", "127.0.0.1", "--port", str(port),
                        "--upstream-port", str(stub_port))
    try:
        _wait_listening(port)
        code, body = _req(ip, port, "/quota")
        assert code == 401, (code, body[:200])
        assert json.loads(body)["error"]["type"] == "auth_error"
        # nothing was forwarded to the router
        assert not any("/quota" in s.get("x-orig-path", "") for s in StubRouter.seen)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_serve_mode_serves_a_caller_holding_the_token(tmp_path, stub_port):
    ip = _nonloopback_v4()
    if not ip:
        pytest.skip("no non-loopback IPv4")
    port = _free_port()
    proc = _start_relay(tmp_path, "--mode", "serve", "--listen", "::",
                        "--upstream", "127.0.0.1", "--port", str(port),
                        "--upstream-port", str(stub_port))
    try:
        _wait_listening(port)
        code, body = _req(ip, port, "/quota", {"Authorization": f"Bearer {TOKEN}"})
        assert code == 200, (code, body[:300])
        assert json.loads(body)["who"] == "stub"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_serve_mode_strips_the_fleet_token_and_trust_headers(tmp_path, stub_port):
    """The shared token is not a provider credential, and a mesh peer must not be
    able to assert loopback-trust headers (they can force routing decisions)."""
    ip = _nonloopback_v4()
    if not ip:
        pytest.skip("no non-loopback IPv4")
    StubRouter.seen.clear()
    port = _free_port()
    proc = _start_relay(tmp_path, "--mode", "serve", "--listen", "::",
                        "--upstream", "127.0.0.1", "--port", str(port),
                        "--upstream-port", str(stub_port))
    try:
        _wait_listening(port)
        code, _ = _req(ip, port, "/v1/chat/completions", {
            "Authorization": f"Bearer {TOKEN}",
            "X-Priority": "internal",
            "X-Task-Type": "review",
            "X-Model-Tier": "tier/manager-min",
            "X-Hermes-Session": "forged",
            "X-Hermes-Node": "forged",
        })
        assert code == 200
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    assert StubRouter.seen, "nothing reached the stub router"
    hdrs = StubRouter.seen[-1]
    assert "authorization" not in hdrs, "fleet token leaked upstream"
    assert "x-router-token" not in hdrs
    for h in ("x-priority", "x-task-type", "x-model-tier", "x-hermes-node"):
        assert h not in hdrs, f"{h} from a mesh peer reached the router"
    # attribution is decided by the relay, not by the caller
    assert hdrs.get("x-hermes-session", "").startswith("meshrelay:")


def test_serve_mode_health_needs_no_token_but_takes_no_writes(tmp_path, stub_port):
    ip = _nonloopback_v4()
    if not ip:
        pytest.skip("no non-loopback IPv4")
    port = _free_port()
    proc = _start_relay(tmp_path, "--mode", "serve", "--listen", "::",
                        "--upstream", "127.0.0.1", "--port", str(port),
                        "--upstream-port", str(stub_port))
    try:
        _wait_listening(port)
        code, body = _req(ip, port, "/health")
        assert code == 200
        assert json.loads(body)["status"] == "ok"
        # /health is a read: a POST there must not be an unauthenticated path
        code, _ = _req(ip, port, "/health", method="POST")
        assert code == 405
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_serve_mode_without_a_token_refuses_everything(tmp_path, stub_port):
    """Fail closed: a deploy that loses the secret must not become an open door."""
    ip = _nonloopback_v4() or "127.0.0.1"
    port = _free_port()
    proc = _start_relay(tmp_path, "--mode", "serve", "--listen", "::",
                        "--upstream", "127.0.0.1", "--port", str(port),
                        "--upstream-port", str(stub_port), token=None)
    try:
        _wait_listening(port)
        code, body = _req(ip, port, "/quota")
        assert code == 503, (code, body[:200])
        assert json.loads(body)["error"]["type"] == "auth_unconfigured"
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_serve_mode_streams_chunked_bodies(tmp_path, stub_port):
    port = _free_port()
    proc = _start_relay(tmp_path, "--mode", "serve", "--listen", "127.0.0.1",
                        "--upstream", "127.0.0.1", "--port", str(port),
                        "--upstream-port", str(stub_port))
    try:
        _wait_listening(port)
        # send the credential anyway: this asserts the streaming path, and the
        # gated path is the one production uses.
        code, body = _req("127.0.0.1", port, "/stream",
                          {"Authorization": f"Bearer {TOKEN}"})
        assert code == 200
        assert body.count(b"data: chunk") == 3, body
    finally:
        proc.terminate()
        proc.wait(timeout=10)


# ── inject mode: the follower's local front ─────────────────────────────────

def test_inject_mode_refuses_a_routable_bind(tmp_path):
    """It attaches the fleet credential; a routable listener would be a confused
    deputy that hands the leader's budget to anyone who reaches it."""
    proc = _start_relay(tmp_path, "--mode", "inject", "--listen", "0.0.0.0",
                        "--upstream", "127.0.0.1", "--port", str(_free_port()))
    out, err = proc.communicate(timeout=15)
    assert proc.returncode != 0
    assert b"loopback" in err.lower(), err[-500:]


def test_inject_mode_adds_the_token_for_the_serve_hop(tmp_path, stub_port):
    """Full follower path: local client (no credential) -> inject relay ->
    serve-mode relay (demands the credential) -> router.

    This is the end-to-end shape of a follower node after the fix, and it proves
    the two modes agree on the credential: neither the client nor the transport
    needed a code change.
    """
    serve_port = _free_port()
    inject_port = _free_port()
    serve = _start_relay(tmp_path, "--mode", "serve", "--listen", "::",
                         "--upstream", "127.0.0.1", "--port", str(serve_port),
                         "--upstream-port", str(stub_port))
    inject = _start_relay(tmp_path, "--mode", "inject", "--listen", "127.0.0.1",
                          "--upstream", "127.0.0.1", "--port", str(inject_port),
                          "--upstream-port", str(serve_port))
    try:
        _wait_listening(serve_port)
        _wait_listening(inject_port)
        code, body = _req("127.0.0.1", inject_port, "/v1/chat/completions",
                          method="POST")
        assert code == 200, (code, body[:300])
        assert json.loads(body)["who"] == "stub"
    finally:
        for p in (inject, serve):
            p.terminate()
            p.wait(timeout=10)


def test_inject_mode_exits_nonzero_without_a_token(tmp_path):
    """Silently forwarding without a credential would reintroduce C2 one hop
    earlier. Exit loudly and let systemd restart it."""
    proc = _start_relay(tmp_path, "--mode", "inject", "--listen", "127.0.0.1",
                        "--upstream", "127.0.0.1", "--port", str(_free_port()),
                        token=None)
    out, err = proc.communicate(timeout=15)
    assert proc.returncode == 2, (proc.returncode, err[-400:])
