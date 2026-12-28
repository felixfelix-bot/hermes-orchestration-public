#!/usr/bin/env python3
"""broker_request.py — a fleet node *requests* a capability from the root.

Connects to the trust root's approval-broker front-end and sends ONE
newline-delimited JSON request, printing the response. This is how a node
*asks*; it can never approve (approval requires an operator identity on the
root).

Transport: a TCP endpoint on the root's mesh address (source-scoped + rate-
limited by nft — see ``scripts/t14-open-firewall.sh``), or a Unix socket for
local operator use. Address forms:
  ``[fd79:...]:8090``  TCP over the mesh
  ``/run/user/1000/approval-broker.sock``  Unix socket

Usage:
  broker_request.py --addr [fd79:...]:8090 --op submit \
      --class high_value_secret --target GH_TOKEN --requester node-a
  broker_request.py --addr [fd79:...]:8090 --op pending
  broker_request.py --addr [fd79:...]:8090 --json '{"op":"get","id":"abc"}'
"""
from __future__ import annotations

import argparse
import json
import socket
import sys


def _connect(addr: str):
    if "/" in addr:                       # Unix socket path
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(addr)
        return s
    host, _, port = addr.rpartition(":")
    host = host.strip("[]")
    return socket.create_connection((host, int(port)), timeout=8)


def send(addr: str, msg: dict) -> dict:
    """Send one request to the broker and return the parsed response."""
    s = _connect(addr)
    try:
        s.sendall((json.dumps(msg) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
    finally:
        s.close()
    return json.loads(buf or b"{}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--addr", required=True, help="[host]:port or /path/to.sock")
    ap.add_argument("--op", default="submit",
                    choices=["submit", "approve", "deny", "get", "pending"])
    ap.add_argument("--class", dest="klass", default="")
    ap.add_argument("--target", default="")
    ap.add_argument("--requester", default="")
    ap.add_argument("--id", default="")
    ap.add_argument("--approver", default="")
    ap.add_argument("--meta", default="", help="JSON meta object")
    ap.add_argument("--json", default="", help="raw JSON request (overrides flags)")
    args = ap.parse_args(argv)

    if args.json:
        msg = json.loads(args.json)
    else:
        msg = {"op": args.op}
        for k in ("klass", "target", "requester", "id", "approver"):
            v = getattr(args, k)
            if v:
                msg["class" if k == "klass" else k] = v
        if args.meta:
            msg["meta"] = json.loads(args.meta)
    if "op" not in msg:
        print("broker_request: no op", file=sys.stderr)
        return 2
    try:
        print(json.dumps(send(args.addr, msg), indent=1))
    except OSError as exc:
        print(f"broker_request: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
