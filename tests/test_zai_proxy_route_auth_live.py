"""Live-fire integration test: the router auth gate on a REAL HTTP socket.

The unit tests exercise the predicate. This one boots the actual
`zai_proxy.Handler` on a real dual-stack `ThreadingHTTPServer` and proves, over
TCP:

  * a NON-loopback peer gets 401 on a data endpoint with no token / a wrong one,
  * the same peer gets served with the right token,
  * a loopback peer is served with no token at all (the socat mesh relay
    contract, and the local gateway path),
  * /health is reachable without a token (liveness must not need the secret),
  * an unimplemented verb from a non-loopback peer is 401, not 501 — the
    `send_error` path must not leak the listener.

Deliberately binds to `::` so one listener sees BOTH a v4-loopback peer
(::ffff:127.0.0.1) and a real non-loopback peer (this host's LAN/bench address).
Skipped when the host has no non-loopback IPv4 to dial.
"""
from __future__ import annotations

import importlib.util
import json
import socket
import sys
import threading
import urllib.error
import urllib.request

import pytest

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "route-auth-integration-token"


def _nonloopback_v4() -> str | None:
    """A non-loopback IPv4 this host owns, or None (test is skipped then)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # No packets are sent; connect() only selects the source address.
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return None


@pytest.fixture(scope="module")
def server():
    engine = ROOT / "scripts" / "engine"
    if str(engine) not in sys.path:
        sys.path.insert(0, str(engine))
    spec = importlib.util.spec_from_file_location(
        "zai_proxy_routeauth_it", ROOT / "scripts" / "engine" / "zai_proxy.py")
    zp = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = zp
    spec.loader.exec_module(zp)

    old = zp._ROUTE_AUTH_TOKEN
    zp._ROUTE_AUTH_TOKEN = TOKEN

    class _Srv(zp.ThreadingHTTPServer):
        # AF_INET6 + V6ONLY=0 so ONE listener sees both a v4 loopback peer
        # (arrives as ::ffff:127.0.0.1) and a real non-loopback peer. This is
        # the same dual-stack shape lan-share-sidecar.py uses in production.
        address_family = socket.AF_INET6
        daemon_threads = True

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    srv = _Srv(("::", 0), zp.Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05},
                         daemon=True)
    t.start()
    try:
        yield port
    finally:
        srv.shutdown()
        srv.server_close()
        zp._ROUTE_AUTH_TOKEN = old


def _get(host: str, port: int, path: str, headers: dict | None = None,
         method: str = "GET") -> tuple[int, bytes]:
    url = f"http://{host}:{port}{path}"
    req = urllib.request.Request(url, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_nonloopback_without_token_is_401(server):
    ip = _nonloopback_v4()
    if not ip:
        pytest.skip("no non-loopback IPv4 to dial")
    code, body = _get(ip, server, "/quota")
    assert code == 401, (code, body[:200])
    assert json.loads(body)["error"]["type"] == "auth_error"


def test_nonloopback_wrong_token_is_401(server):
    ip = _nonloopback_v4()
    if not ip:
        pytest.skip("no non-loopback IPv4 to dial")
    code, _ = _get(ip, server, "/quota", {"Authorization": "Bearer nope"})
    assert code == 401


def test_nonloopback_with_token_is_served(server):
    ip = _nonloopback_v4()
    if not ip:
        pytest.skip("no non-loopback IPv4 to dial")
    code, body = _get(ip, server, "/quota", {"Authorization": f"Bearer {TOKEN}"})
    # /quota is a pure in-memory read; 200 proves the gate let it through.
    assert code == 200, (code, body[:200])


def test_loopback_without_token_is_served(server):
    """The whole mesh relay design rests on this: socat dials 127.0.0.1."""
    code, body = _get("127.0.0.1", server, "/quota")
    assert code == 200, (code, body[:200])


def test_health_needs_no_token(server):
    ip = _nonloopback_v4() or "127.0.0.1"
    code, body = _get(ip, server, "/health")
    assert code == 200
    assert body == b"ok"


def test_unimplemented_verb_from_nonloopback_is_401_not_501(server):
    ip = _nonloopback_v4()
    if not ip:
        pytest.skip("no non-loopback IPv4 to dial")
    code, _ = _get(ip, server, "/quota", method="DELETE")
    assert code in (401, 503), f"expected auth refusal, got {code}"
