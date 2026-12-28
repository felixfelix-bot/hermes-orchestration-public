#!/usr/bin/env python3
"""router_status.py — show the last resolved model/lane/cost from the live router.

Calls GET http://127.0.0.1:9099/v1/route/last (loopback is auth-exempt; a token
is sent if present in DISPATCH_GATE_PROXY_TOKEN or ~/.hermes/bot/router_token).
Use --watch for a live statusline; --json for machine output.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "engine" / "src"))
try:
    from route_visibility import format_route
except Exception:
    def format_route(rec):
        return json.dumps(rec)


def fetch(url: str, session: str | None = None, timeout: float = 3.0) -> dict:
    q = url.rstrip("/") + "/v1/route/last"
    if session:
        q += "?session=" + urllib.parse.quote(session)
    headers = {}
    tok = os.environ.get("DISPATCH_GATE_PROXY_TOKEN", "").strip()
    if not tok:
        f = Path.home() / ".hermes" / "bot" / "router_token"
        try:
            if f.is_file():
                tok = f.read_text().strip()
        except Exception:
            pass
    if tok:
        headers["Authorization"] = "Bearer " + tok
    req = urllib.request.Request(q, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="http://127.0.0.1:9099")
    ap.add_argument("--session", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--interval", type=float, default=1.0)
    args = ap.parse_args(argv)
    while True:
        try:
            rec = fetch(args.url, args.session)
        except Exception as exc:
            rec = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if args.json:
            print(json.dumps(rec, default=str))
        else:
            print(format_route(rec), flush=True)
        if not args.watch:
            return 0 if rec.get("ok") else 1
        time.sleep(max(0.2, args.interval))


if __name__ == "__main__":
    import urllib.parse
    raise SystemExit(main())
