#!/usr/bin/env python3
"""lan-share-sidecar.py — token-authed LAN/FIPS front for the flat router.

Listens on [::]:9098 (dual-stack: v4 for the LAN/mDNS dial target, v6 for the
FIPS mesh) and forwards to zai_proxy on 127.0.0.1:9099, so fleet
nodes (node-b, laptops) can use CW's market-based router as their SINGLE quota
authority instead of holding duplicate upstream keys (fleet P1, t_d219612e).

Auth model:
  * Every request must carry the share token: either ``Authorization: Bearer
    <token>`` or ``X-Router-Token: <token>``. The hermes zai provider sends
    ``Authorization: Bearer $GLM_API_KEY`` natively, so a client only needs
    GLM_API_KEY=<share token> — no client-side code change.
  * ``/health`` is exempt (liveness probes must not need the secret).
  * Unauthorized -> 401 with a JSON body. Nothing is forwarded.

Hygiene at the boundary (the proxy is otherwise loopback-only):
  * Strip inbound ``Authorization`` — the LAN token is NOT a provider
    credential and must never reach an upstream provider.
  * Strip inbound loopback-trust headers (X-Priority, X-Task-Type,
    X-Model-Tier, X-Hermes-Session, X-Hermes-Tunnel, X-Hermes-Node) so a LAN
    caller cannot self-classify as sold/internal or spoof attribution.
  * Inject ``X-Hermes-Session: lanshare:<client-ip>`` when absent, so every
    forwarded request is attributable in api_calls.session_id.

Streaming-safe: mirrors tag-sidecar.py's chunked re-framing (HTTP/1.1, manual
chunk framing when the upstream sends no Content-Length).

Config (env): LAN_SHARE_PORT (9098), LAN_SHARE_TOKEN_FILE
(~/.hermes/bot/lan_share_token), LAN_SHARE_UPSTREAM (127.0.0.1:9099).

Usage:  python3 lan-share-sidecar.py
Systemd: ~/.config/systemd/user/lan-share-sidecar.service (role 83)
"""
from __future__ import annotations

import http.client
import http.server
import json
import os
import socket
import sys
import threading

PORT = int(os.environ.get("LAN_SHARE_PORT", "9098"))
UPSTREAM_HOST, UPSTREAM_PORT = (os.environ.get("LAN_SHARE_UPSTREAM", "127.0.0.1:9099")
                                .rsplit(":", 1))
UPSTREAM_PORT = int(UPSTREAM_PORT)
TOKEN_FILE = os.environ.get("LAN_SHARE_TOKEN_FILE",
                            os.path.expanduser("~/.hermes/bot/lan_share_token"))

# Headers that carry loopback trust inside the proxy. A LAN client must not be
# able to set them — they are decided HERE (attribution) or upstream (routing).
_TRUST_HEADERS = ("x-priority", "x-task-type", "x-model-tier",
                  "x-hermes-session", "x-hermes-tunnel", "x-hermes-node",
                  "authorization", "x-router-token")

_token_cache: dict = {"token": None, "mtime": 0.0, "lock": threading.Lock()}


def _load_token() -> str:
    """Read the share token; cached, reloaded when the file changes (rotate
    without a restart). Empty string when unset -> sidecar refuses traffic."""
    try:
        st = os.stat(TOKEN_FILE)
        with _token_cache["lock"]:
            if _token_cache["token"] is not None and st.st_mtime == _token_cache["mtime"]:
                return _token_cache["token"]
            with open(TOKEN_FILE, "r", encoding="utf-8") as fh:
                tok = fh.read().strip()
            _token_cache["token"] = tok
            _token_cache["mtime"] = st.st_mtime
            return tok
    except FileNotFoundError:
        print(f"[lan-share] FATAL: token file {TOKEN_FILE} missing — "
              "refusing all traffic", file=sys.stderr)
        return ""
    except OSError as exc:
        print(f"[lan-share] token read error: {exc}", file=sys.stderr)
        return _token_cache["token"] or ""


def _authorized(headers) -> bool:
    tok = _load_token()
    if not tok:
        return False  # fail closed: no token configured -> nobody gets in
    supplied = ""
    auth = headers.get("Authorization", "") or ""
    if auth[:7].lower() == "bearer ":
        supplied = auth[7:].strip()
    if not supplied:
        supplied = (headers.get("X-Router-Token", "") or "").strip()
    return bool(supplied) and supplied == tok


class LanShareHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "lan-share/1.0"

    def log_message(self, fmt, *args):  # journal-friendly one-liners
        sys.stderr.write("[lan-share] %s %s\n" % (self.address_string(),
                                                  fmt % args))

    # ── auth gate ────────────────────────────────────────────────────────────
    def _gate(self) -> bool:
        if self.path.split("?")[0] in ("/health", "/healthz"):
            return True  # exempt: liveness only, never forwards upstream
        if _authorized(self.headers):
            return True
        body = json.dumps({"error": {"message": "unauthorized: router share "
                                     "token required (Authorization: Bearer "
                                     "or X-Router-Token)", "type": "auth_error"},
                           "status": 401}).encode()
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        self.wfile.write(body)
        return False

    # ── forwarding ───────────────────────────────────────────────────────────
    def _forward(self):
        if not self._gate():
            return
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length > 0 else None

        client_ip = self.client_address[0]
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in _TRUST_HEADERS and k.lower() != "host"}
        # Attribution decided at the boundary: one stable session id per
        # client IP. Injected AFTER stripping any client-supplied value.
        # 127.0.0.1 peers are SSH -L tunnels (the sshd dials us locally) —
        # label them so tunnel traffic stays distinguishable from direct LAN.
        if client_ip in ("127.0.0.1", "::1"):
            headers["X-Hermes-Session"] = "lanshare:tunnel"
            headers["X-Hermes-Tunnel"] = "lan-share"
        else:
            headers["X-Hermes-Session"] = f"lanshare:{client_ip}"
        headers["Host"] = f"{UPSTREAM_HOST}:{UPSTREAM_PORT}"

        try:
            conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT,
                                              timeout=600)
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            resp_header_map = {k.lower(): v for k, v in resp.getheaders()}

            self.send_response(resp.status)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection",
                                     "content-length"):
                    self.send_header(k, v)
            if "content-length" not in resp_header_map:
                self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()

            if "content-length" in resp_header_map:
                while True:
                    chunk = resp.read(8192)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            else:  # streaming: manual chunk framing (see tag-sidecar.py)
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
                if not self.headers.get("__responded__"):
                    body = json.dumps({"error": {"message": f"upstream router "
                                             f"unreachable: {exc}",
                                                 "type": "upstream_error"},
                                       "status": 502}).encode()
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.close_connection = True
                    self.end_headers()
                    self.wfile.write(body)
            except Exception:
                pass  # headers already sent mid-stream; the drop says it

    def do_GET(self):
        if self.path.split("?")[0] in ("/health", "/healthz"):
            body = json.dumps({"status": "ok", "service": "lan-share-sidecar",
                               "upstream": f"{UPSTREAM_HOST}:{UPSTREAM_PORT}",
                               "auth": "token-required",
                               "token_configured": bool(_load_token())}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()
            self.wfile.write(body)
            return
        self._forward()

    do_POST = _forward
    do_PUT = _forward
    do_DELETE = _forward
    do_PATCH = _forward
    do_OPTIONS = _forward

    def do_HEAD(self):
        self.do_GET()


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    # Dual-stack, deliberately.
    #
    # This listener serves two dial targets: the LAN (mDNS / IPv4) and the FIPS
    # mesh, whose fips0 interface is IPv6-only. Binding plain AF_INET refused
    # every v6 connection, which is why the fleet fallback was still written as a
    # NetBird overlay address instead of a FIPS one — measured 2026-11-27 from
    # node-b: ping6 to the router 0% loss / 2.19 ms, sshd :22 reachable, but :9098
    # "Connection refused".
    #
    # AF_INET6 with IPV6_V6ONLY=0 accepts v4-mapped connections too, so ONE
    # listener covers both families. ufw tracking was the original reason for
    # plain v4; that concern is real, so the v4 surface is unchanged — the port
    # still arrives on the same interface, just additionally addressable as v6.
    address_family = socket.AF_INET6

    def server_bind(self):
        # The kernel default for IPV6_V6ONLY varies (Linux: 0, some BSDs: 1).
        # Set it explicitly so "dual-stack" is a property of this file and not of
        # the host's sysctl.
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main() -> int:
    bind = os.environ.get("LAN_SHARE_BIND", "::")
    tok = _load_token()
    if not tok:
        # Fail fast at start (not per-request) so a deploy without a token is
        # loud — but keep serving /health so monitoring can see the problem.
        print("[lan-share] WARNING: no token configured; only /health will "
              "answer", file=sys.stderr)
    srv = Server((bind, PORT), LanShareHandler)
    print(f"[lan-share] listening on {bind}:{PORT} (dual-stack v4+v6) -> "
          f"{UPSTREAM_HOST}:{UPSTREAM_PORT}", file=sys.stderr)

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
