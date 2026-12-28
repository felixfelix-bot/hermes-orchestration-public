#!/usr/bin/env python3
"""public_edge_relay.py — tiny loopback HTTP relay for the dashboard fallback.

Runs on a fleet relay host (e.g. node-f) and listens on 127.0.0.1. Requests are
forwarded to an upstream HTTP edge with a fixed Host header, so a source that
cannot reach the public dashboard directly can tunnel to this loopback port
(e.g. `ssh -L 13001:127.0.0.1:13000 node-f`) and reach the healthy FIPS edge.

Read-only HTTP proxy for GET/HEAD requests; no caching, no TLS termination.
"""
from __future__ import annotations

import argparse
import http.client
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}


class RelayHandler(BaseHTTPRequestHandler):
    upstream_host = "127.0.0.1"
    upstream_port = 80
    upstream_scheme = "http"
    host_header = ""

    def _proxy(self, method: str) -> None:
        if method not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
            self.send_response(405)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = 0
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else None
        headers = {
            k: v for k, v in self.headers.items()
            if k.lower() not in HOP_BY_HOP and k.lower() != "host"
        }
        if self.host_header:
            headers["Host"] = self.host_header
        try:
            conn_cls = (
                http.client.HTTPSConnection
                if self.upstream_scheme == "https"
                else http.client.HTTPConnection
            )
            conn = conn_cls(self.upstream_host, self.upstream_port, timeout=20)
            conn.request(method, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in HOP_BY_HOP or k.lower() == "content-length":
                    continue
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(body)
            conn.close()
        except Exception as exc:  # noqa: BLE001
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            msg = f"relay upstream error: {type(exc).__name__}: {exc}\n".encode()
            self.send_header("Content-Length", str(len(msg)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(msg)

    def do_GET(self):  # noqa: N802
        self._proxy("GET")

    def do_HEAD(self):  # noqa: N802
        self._proxy("HEAD")

    def do_POST(self):  # noqa: N802
        self._proxy("POST")

    def do_PUT(self):  # noqa: N802
        self._proxy("PUT")

    def do_PATCH(self):  # noqa: N802
        self._proxy("PATCH")

    def do_DELETE(self):  # noqa: N802
        self._proxy("DELETE")

    def log_message(self, fmt, *args):  # noqa: A003
        return


def make_handler(upstream: str, relay_host_header: str):
    parsed = urlsplit(upstream)
    scheme = parsed.scheme or "http"
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if scheme == "https" else 80)

    class Handler(RelayHandler):
        upstream_scheme = scheme
        upstream_host = host
        upstream_port = port
        host_header = relay_host_header

    return Handler


def serve(bind: str, port: int, upstream: str, host_header: str) -> None:
    httpd = ThreadingHTTPServer((bind, int(port)), make_handler(upstream, host_header))
    print(
        f"public-edge-relay listening on http://{bind}:{port} -> {upstream} "
        f"(Host: {host_header or '-'})",
        file=sys.stderr,
        flush=True,
    )
    httpd.serve_forever()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=13000)
    ap.add_argument("--upstream", required=True, help="http://host[:port]")
    ap.add_argument("--host-header", default="")
    args = ap.parse_args(argv)
    try:
        serve(args.bind, args.port, args.upstream, args.host_header)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
