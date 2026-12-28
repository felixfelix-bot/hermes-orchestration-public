#!/usr/bin/env python3
"""router_share.py — expose the local flat router on the FIPS mesh (Phase U).

Binds socat to this node's fips0 address on the router port and forwards to the
local proxy (127.0.0.1:9099). Used by router-share-forward.service on the root.
"""
from __future__ import annotations

import os
import subprocess
import sys

PORT = os.environ.get("ROUTER_PORT", "9099")


def fips0_addr() -> str:
    try:
        out = subprocess.run(["ip", "-6", "-o", "addr", "show", "dev", "fips0",
                              "scope", "global"], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return ""
    for tok in out.split():
        if tok.startswith("fd") and "/" in tok:
            return tok.split("/")[0]
    return ""


def main() -> int:
    addr = fips0_addr()
    if not addr:
        print("router_share: no fips0 global address", file=sys.stderr)
        return 1
    os.execvp("socat", ["socat",
                        f"TCP6-LISTEN:{PORT},bind=[{addr}],fork,reuseaddr",
                        f"TCP:127.0.0.1:{PORT}"])
    return 0  # unreachable


if __name__ == "__main__":
    raise SystemExit(main())
