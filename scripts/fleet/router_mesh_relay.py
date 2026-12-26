#!/usr/bin/env python3
"""router_mesh_relay.py — the authenticated seam between the fleet mesh and the
flat router.

WHY THIS FILE EXISTS (audit 2026-12-04, C2 + H3)
------------------------------------------------
Router sharing over the mesh is *intentional*: one node holds the LLM credential
and serves the flat router; every other node forwards `127.0.0.1:9099` to it so
`model.base_url` stays local everywhere, and failover is transparent.

The transport used to be `socat`:

    leader    socat TCP6-LISTEN:9099,bind=[<fips0>] TCP:127.0.0.1:9099
    follower  socat TCP-LISTEN:9099 TCP6:<leader>:9099

socat is a raw byte relay. Three consequences, all measured:

  1. No authentication was possible. Every mesh peer — and anything that had
     compromised a peer — could run a completion on the fleet's budget. Proven
     from node-b against node-f over fips0: HTTP 200, no credential.
  2. It re-dials from **loopback**, so the router could not tell a local caller
     from a mesh one. A token check inside zai_proxy.py is therefore necessary
     but NOT sufficient: the mesh-facing hop is loopback by the time the proxy
     sees it. The auth boundary must be this hop.
  3. The follower bound `*:9099` (0.0.0.0), so any host that could reach the
     follower's LAN address could use the *leader's* credential through it.

This relay replaces both socat hops with ONE HTTP-aware component that holds the
shared secret, in two modes:

  --mode serve   (leader)    listen on the node's fips0 address, REQUIRE the
                             router token, forward to 127.0.0.1:<port>.
  --mode inject  (follower)  listen on 127.0.0.1:<port> ONLY, forward to
                             <leader fips0>:<port> and ADD the token.

Why `inject` binds loopback only: the token is the fleet's credential. A
token-injecting listener on a routable address is a confused deputy — it would
hand the leader's budget to whoever reached it, unauthenticated. The bind is
enforced (see `_assert_loopback_bind`), not merely documented.

Why the follower's local clients need no change: their processes still dial
`127.0.0.1:9099`, which is now the relay instead of socat. Same trust level as
before (any local process on that node can use the router — unchanged), so a
fleet of 40 profiles does not need 40 credential updates and the deploy cannot
silently 401 the whole node.

THREAT MODEL, STATED PLAINLY
----------------------------
This is authentication of a *shared* credential: every fleet member holds the
same token. It answers "is this caller a fleet member?" — not "which member?".
It does not stop a peer that has already read the token (a compromised peer with
root can). Per-node credentials (e.g. mutual TLS on the FIPS identity) are the
next step and are out of scope here. The nft source-scoping that shipped in
role 17 bounds WHICH hosts may even open the socket; this bounds WHO is
answered. Neither alone closes C2.

Auth surface
------------
  * `Authorization: Bearer <token>` (what the hermes zai provider sends, so a
    client needs no code change) or `X-Router-Token: <token>`.
  * `/health` and `/healthz` are exempt: liveness must not require the secret.
  * Everything else — completions, `/quota`, `/v1/pricing`, `/kalman-pricing`,
    `/pressure`, `/tier`, route quotes — requires the token. They expose budget
    or cost structure.
  * Comparison is constant-time.
  * FAIL CLOSED: no token configured ⇒ the relay refuses to start serving rather
    than becoming an open door. (serve mode also refuses any traffic; inject
    mode exits non-zero so systemd restarts it visibly.)

Hygiene at the boundary
-----------------------
`serve` mode strips what a mesh peer must not be able to assert:
  * `Authorization` / `X-Router-Token` — the fleet token is not a provider
    credential and must never reach an upstream provider;
  * `X-Priority`, `X-Task-Type`, `X-Model-Tier`, `X-Hermes-Session`,
    `X-Hermes-Tunnel`, `X-Hermes-Node` — these are loopback-trust headers inside
    the proxy (they can force a review-family route or self-classify as
    internal). A remote peer must not set them.
It then injects `X-Hermes-Session: meshrelay:<ip>` so mesh traffic stays
attributable in the api_calls ledger.

Streaming
---------
LLM responses are chunked and long-lived. Body framing mirrors
`lan-share-sidecar.py` (HTTP/1.1, manual chunk framing when the upstream sends
no Content-Length), so SSE works and nothing buffers the whole stream.

Config (env)
------------
  ROUTER_RELAY_MODE          serve | inject
  ROUTER_RELAY_PORT          default 9099
  ROUTER_RELAY_LISTEN        serve: the fips0 address to bind (required)
                             inject: default 127.0.0.1, must be loopback
  ROUTER_RELAY_UPSTREAM      serve: default 127.0.0.1
                             inject: the leader's fips0 address (required)
  ROUTER_RELAY_TOKEN_FILE    default ~/.hermes/bot/router_token (0600)
  DISPATCH_GATE_PROXY_TOKEN  env alternative to the file (OpenBao/systemd path)

Usage
  python3 router_mesh_relay.py --mode serve  --listen fd36:…::bb0
  python3 router_mesh_relay.py --mode inject --upstream fd36:…::bb0
"""
from __future__ import annotations

import argparse
import hmac
import http.client
import http.server
import ipaddress
import json
import os
import socket
import sys
import threading

PORT = int(os.environ.get("ROUTER_RELAY_PORT", "9099"))
TOKEN_ENV = os.environ.get("ROUTER_RELAY_TOKEN_ENV", "DISPATCH_GATE_PROXY_TOKEN")
TOKEN_FILE = os.environ.get(
    "ROUTER_RELAY_TOKEN_FILE",
    os.path.expanduser("~/.hermes/bot/router_token"))
# Timeouts: LLM generations are slow, but a dead leader must not pin a thread
# forever. 600 s matches lan-share-sidecar; connect separately so a black hole
# fails in seconds, not minutes. 3 s preserves the socat `connect-timeout=3` this
# relay replaced (WS1, tests/test_router_forward_timeout.py) — the follower must
# fail fast rather than hang when the leader is unreachable.
READ_TIMEOUT_S = float(os.environ.get("ROUTER_RELAY_TIMEOUT_S", "600") or 600)
CONNECT_TIMEOUT_S = float(os.environ.get("ROUTER_RELAY_CONNECT_TIMEOUT_S", "3") or 3)


# Headers a mesh peer must not be able to assert to the proxy.
_STRIP_HEADERS = frozenset({
    "authorization", "x-router-token",
    "x-priority", "x-task-type", "x-model-tier",
    "x-hermes-session", "x-hermes-tunnel", "x-hermes-node",
})
_EXEMPT_PATHS = frozenset({"/health", "/healthz"})

_token_cache: dict = {"token": None, "mtime": 0.0, "lock": threading.Lock()}


def load_token() -> str:
    """Read the shared router token: env first, then the 0600 file.

    Cached by mtime so a rotation is picked up without a restart but a request
    never pays for a stat storm. Whitespace-only is UNSET — an empty `.env` line
    must not become a valid credential.
    """
    env = (os.environ.get(TOKEN_ENV, "") or "").strip()
    if env:
        return env
    try:
        st = os.stat(TOKEN_FILE)
    except OSError:
        return ""
    with _token_cache["lock"]:
        if _token_cache["token"] is not None and st.st_mtime == _token_cache["mtime"]:
            return _token_cache["token"]
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8", errors="ignore") as fh:
                tok = fh.read().strip()
        except OSError:
            return _token_cache["token"] or ""
        _token_cache["token"] = tok
        _token_cache["mtime"] = st.st_mtime
        return tok


def authorized(headers, token: str) -> bool:
    if not token:
        return False                      # fail closed
    supplied = ""
    auth = (headers.get("Authorization", "") or "").strip()
    if auth[:7].lower() == "bearer ":
        supplied = auth[7:].strip()
    if not supplied:
        supplied = (headers.get("X-Router-Token", "") or "").strip()
    if not supplied:
        return False
    try:
        return hmac.compare_digest(supplied.encode(), token.encode())
    except Exception:
        return False


def path_needs_auth(path: str) -> bool:
    try:
        return (str(path or "").split("?", 1)[0] or "/") not in _EXEMPT_PATHS
    except Exception:
        return True


def is_loopback(addr: str) -> bool:
    try:
        return ipaddress.ip_address(str(addr).strip().strip("[]")).is_loopback
    except ValueError:
        return False


def _assert_loopback_bind(addr: str) -> None:
    """inject mode holds the fleet credential — it may only listen on loopback.

    Enforced, not documented: a routable token-injecting listener would hand the
    router to anyone who can reach it, with the fleet's credential attached.
    """
    if not is_loopback(addr):
        raise SystemExit(
            f"router-relay: refusing to bind inject-mode listener on {addr!r} — "
            "it attaches the fleet router token, so it must be loopback-only "
            "(127.0.0.1 / ::1). Use --mode serve on a mesh address instead.")


def _json(handler, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Connection", "close")
    handler.close_connection = True
    handler.end_headers()
    handler.wfile.write(body)


class RelayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "router-relay/1.0"

    # set by the factory below
    mode = "serve"
    upstream_host = "127.0.0.1"
    upstream_port = PORT

    def log_message(self, fmt, *args):
        sys.stderr.write("[router-relay] %s %s\n" % (self.address_string(), fmt % args))

    # ── auth ────────────────────────────────────────────────────────────────
    def _gate(self) -> bool:
        peer = self.client_address[0] if self.client_address else ""
        # Loopback is exempt: local code on this node already holds the provider
        # keys, so requiring the fleet token from it buys nothing — and it keeps
        # this mode composable (an inject-mode relay on the same host, a curl
        # from a root shell) and identical to zai_proxy's own rule. In
        # production serve mode binds the fips0 address, so the only loopback
        # peers are local processes.
        if is_loopback(peer):
            return self._gate_verb()
        if path_needs_auth(self.path):
            tok = load_token()
            if not authorized(self.headers, tok):
                if tok:
                    _json(self, 401, {"error": {
                        "message": "unauthorized: the fleet router token is required "
                                   "(Authorization: Bearer <token> or X-Router-Token)",
                        "type": "auth_error", "status": 401}})
                else:
                    _json(self, 503, {"error": {
                        "message": "router relay has no token configured — refusing to "
                                   "serve rather than act as an open door",
                        "type": "auth_unconfigured", "status": 503}})
                return False
        return self._gate_verb()

    def _gate_verb(self) -> bool:
        # /health is a liveness READ; never allow it to be an unauthenticated
        # path into the proxy for another verb.
        if not path_needs_auth(self.path) and self.command not in ("GET", "HEAD"):
            _json(self, 405, {"error": {"message": "method not allowed on /health",
                                        "type": "method_error", "status": 405}})
            return False
        return True

    # ── forwarding ──────────────────────────────────────────────────────────
    def _read_request_body(self) -> bytes | None:
        """Consume the request body, chunked or fixed-length.

        http.client re-frames what we hand it, so the inbound framing is NOT
        forwarded. Reading chunked here matters: an LLM SDK is free to stream a
        request body, and silently forwarding `body=None` while passing the
        `Transfer-Encoding: chunked` header would hang the upstream read.
        """
        te = (self.headers.get("Transfer-Encoding", "") or "").lower()
        if "chunked" in te:
            out = bytearray()
            while True:
                line = self.rfile.readline(65537)
                if not line:
                    break
                try:
                    size = int(line.split(b";", 1)[0].strip() or b"0", 16)
                except ValueError:
                    break
                if size == 0:
                    # trailing headers, then blank line
                    while True:
                        trailer = self.rfile.readline(65537)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                out += self.rfile.read(size)
                self.rfile.read(2)  # CRLF after each chunk
            return bytes(out) or None
        length = int(self.headers.get("Content-Length", 0) or 0)
        return self.rfile.read(length) if length > 0 else None

    def _forward(self):
        if not self._gate():
            return
        body = self._read_request_body()

        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in _STRIP_HEADERS
                   and k.lower() not in ("host", "transfer-encoding")}

        if self.mode == "serve":
            # Attribution is decided HERE for mesh traffic (the peer cannot set
            # it). Loopback peers are local processes / SSH tunnels.
            ip = self.client_address[0] if self.client_address else ""
            if is_loopback(ip):
                headers["X-Hermes-Session"] = "meshrelay:tunnel"
                headers["X-Hermes-Tunnel"] = "router-relay"
            else:
                headers["X-Hermes-Session"] = f"meshrelay:{ip}"
        else:
            # inject: attach the fleet credential. Keep the client's own
            # attribution; it is the same node's local trust domain.
            tok = load_token()
            if not tok:
                _json(self, 503, {"error": {
                    "message": "router relay has no token configured",
                    "type": "auth_unconfigured", "status": 503}})
                return
            headers["Authorization"] = f"Bearer {tok}"
            headers.setdefault("X-Hermes-Session", "meshrelay:inject")

        headers["Host"] = f"{self.upstream_host}:{self.upstream_port}"

        try:
            conn = http.client.HTTPConnection(self.upstream_host, self.upstream_port,
                                              timeout=CONNECT_TIMEOUT_S)
            conn.connect()
            conn.sock.settimeout(READ_TIMEOUT_S)
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            hmap = {k.lower(): v for k, v in resp.getheaders()}

            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection",
                                     "content-length"):
                    self.send_header(k, v)
            if "content-length" not in hmap:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()

            if "content-length" in hmap:
                while True:
                    chunk = resp.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:  # streaming: manual chunk framing (SSE-safe, matches lan-share)
                while True:
                    chunk = resp.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(b"%x\r\n" % len(chunk))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            conn.close()
        except (ConnectionError, socket.timeout, OSError) as exc:
            try:
                _json(self, 502, {"error": {
                    "message": f"router unreachable at "
                               f"{self.upstream_host}:{self.upstream_port}: {exc}",
                    "type": "upstream_error", "status": 502}})
            except Exception:
                pass  # headers already sent mid-stream; the drop says it

    def do_GET(self):
        if self.path.split("?")[0] in _EXEMPT_PATHS:
            # Answer liveness locally: it must not depend on the upstream being
            # up, and it must never need the secret.
            _json(self, 200, {"status": "ok", "service": "router-mesh-relay",
                              "mode": self.mode,
                              "upstream": f"{self.upstream_host}:{self.upstream_port}",
                              "auth": "token-required",
                              "token_configured": bool(load_token())})
            return
        self._forward()

    def do_HEAD(self):
        self.do_GET()

    do_POST = _forward
    do_PUT = _forward
    do_DELETE = _forward
    do_PATCH = _forward
    do_OPTIONS = _forward


def make_server(listen: str, port: int, mode: str, upstream: str,
                upstream_port: int) -> http.server.ThreadingHTTPServer:
    """Build the listener, dual-stack when binding a v6 address.

    The mesh is IPv6-only, but a follower relays to its own `127.0.0.1`, so both
    families occur. AF_INET6 + V6ONLY=0 covers both with one socket (the same
    shape lan-share-sidecar uses, and the reason its mesh path works at all).
    """
    handler = type("BoundRelayHandler", (RelayHandler,), {
        "mode": mode,
        "upstream_host": upstream,
        "upstream_port": upstream_port,
    })

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True
        if ":" in listen:
            address_family = socket.AF_INET6

        def server_bind(self):
            if self.address_family == socket.AF_INET6:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    return Server((listen, port), handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mode", choices=("serve", "inject"), required=True)
    ap.add_argument("--listen", default=None,
                    help="serve: fips0 address (required). inject: default 127.0.0.1")
    ap.add_argument("--upstream", default=None,
                    help="serve: default 127.0.0.1. inject: leader fips0 address.")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--upstream-port", type=int, default=PORT)
    args = ap.parse_args(argv)

    if args.mode == "serve":
        listen = (args.listen or os.environ.get("ROUTER_RELAY_LISTEN") or "").strip()
        if not listen:
            raise SystemExit("router-relay: --mode serve needs --listen <fips0 address>")
        upstream = (args.upstream or os.environ.get("ROUTER_RELAY_UPSTREAM")
                    or "127.0.0.1").strip()
    else:
        listen = (args.listen or os.environ.get("ROUTER_RELAY_LISTEN")
                  or "127.0.0.1").strip()
        _assert_loopback_bind(listen)
        upstream = (args.upstream or os.environ.get("ROUTER_RELAY_UPSTREAM") or "").strip()
        if not upstream:
            raise SystemExit("router-relay: --mode inject needs --upstream <leader address>")

    tok = load_token()
    if not tok:
        # Loud, and fail closed. serve mode still binds so /health can report the
        # problem to monitoring instead of the unit crash-looping invisibly.
        print(f"[router-relay] WARNING: no token configured ({TOKEN_ENV} unset and "
              f"{TOKEN_FILE} missing) — {'all traffic refused' if args.mode == 'serve' else 'INJECT MODE CANNOT AUTH'}; "
              "only /health will answer", file=sys.stderr)
        if args.mode == "inject":
            return 2

    srv = make_server(listen, args.port, args.mode, upstream, args.upstream_port)
    print(f"[router-relay] {args.mode}: listening on [{listen}]:{args.port} -> "
          f"{upstream}:{args.upstream_port} (auth={'on' if tok else 'UNCONFIGURED'})",
          file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
