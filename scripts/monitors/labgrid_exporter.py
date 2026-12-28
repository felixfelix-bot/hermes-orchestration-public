#!/usr/bin/env python3
"""labgrid_exporter — expose bench-router state as Prometheus metrics.

WHY THIS EXISTS (2026-12-09)
----------------------------
The fleet owns five labgrid places on node-f:

    archy-vm, comfast, gl-mt3000, tollgate-af92, tollgate-d8ba

They are physical/VM routers under serial-console control. Measured today:

  * labgrid coordinator is LIVE at node-f.fips:20408;
  * `labgrid-client places` lists all five;
  * gl-mt3000 was ACQUIRED by node-f/fleet (with NetworkService + RawSerialPort);
  * the routers themselves are POWERED OFF — 192.0.2.50.205 (gl-mt3000) and
    .219 (comfast) answer neither ping, SSH nor HTTP;
  * NOTHING exports labgrid state to Prometheus, so none of this was visible
    anywhere except by running a CLI by hand.

That is the gap this closes. A router bench whose acquisition state and place
inventory live only in an interactive CLI cannot be monitored, cannot alert when
a place is left leased for days, and cannot show a router that has silently gone
missing from the registry.

DESIGN
------
labgrid has no metrics endpoint and its Python client is a library, so this
shells out to `labgrid-client` (the same CLI an operator uses) and translates:

    labgrid_place_present      1 per registered place
    labgrid_place_acquired     1 when a place is leased, with the acquirer label
    labgrid_place_resource     1 per resource exposed by a place
    labgrid_coordinator_up     1 when `places` succeeded
    labgrid_exporter_scrape_ok 1 when at least one place was read

READ-ONLY. It runs `places` / `resources` / `show` — none of which mutate a
place. It never acquires, releases or powers anything.

FAIL-SOFT AND LOUD: if the coordinator is unreachable, `labgrid_coordinator_up`
goes 0 and NO place series are emitted. It never reports zero places, because
"the bench is empty" and "I could not reach the coordinator" must not look the
same on a graph.

Usage:
    labgrid_exporter.py                # serve on :9102
    labgrid_exporter.py --once         # print metrics, exit (for tests)
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

COORDINATOR = os.environ.get("LABGRID_COORDINATOR", "node-f.fips:20408")
PORT = int(os.environ.get("LABGRID_EXPORTER_PORT", "9102"))
CLIENT = shutil.which("labgrid-client") or "labgrid-client"
TIMEOUT = float(os.environ.get("LABGRID_TIMEOUT", "20"))

# Places we EXPECT, from the canonical registry. A place registered upstream but
# absent here (or vice versa) is drift worth seeing, so this is a floor for the
# "expected" metric rather than a filter.
EXPECTED = os.environ.get(
    "LABGRID_EXPECTED_PLACES",
    "archy-vm,comfast,gl-mt3000,tollgate-af92,tollgate-d8ba",
).split(",")


def _run(args: list[str]) -> tuple[int, str]:
    """Run a labgrid-client command. Never raises; returns (rc, stdout)."""
    try:
        p = subprocess.run(
            [CLIENT, "-x", COORDINATOR, *args],
            capture_output=True, text=True, timeout=TIMEOUT,
        )
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (subprocess.TimeoutExpired, OSError):
        return 1, ""


def _esc(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"')


def collect() -> list[str]:
    out: list[str] = []

    rc, text = _run(["places"])
    coordinator_up = 1 if rc == 0 and text.strip() else 0
    out.append(f"labgrid_coordinator_up {coordinator_up}")
    out.append(
        f'labgrid_coordinator_info{{coordinator="{_esc(COORDINATOR)}"}} 1'
    )
    if not coordinator_up:
        # Deliberately emit NO place series. An unreachable coordinator and an
        # empty bench must not render identically.
        out.append("labgrid_exporter_scrape_ok 0")
        return out

    places = [ln.strip() for ln in text.splitlines() if ln.strip()]
    seen = set()
    for place in places:
        seen.add(place)
        out.append(f'labgrid_place_present{{place="{_esc(place)}"}} 1')

        rc2, show = _run(["-p", place, "show"])
        acquired = 0
        acquirer = ""
        resources: set[str] = set()
        if rc2 == 0:
            m = re.search(r"^\s*acquired:\s*(\S+)", show, re.M | re.I)
            if m:
                who = m.group(1).strip()
                if who and who.lower() not in ("none", "null", "-"):
                    acquired, acquirer = 1, who
            # Resource ids look like `node-f/<place>/<Kind>/<Name>`. Capture the
            # Kind and the Name only: the raw `show` output also mentions
            # `node-f/<place>/<Kind>/*` (a wildcard) and repeats kinds inside
            # "Acquired resource ..." prose, which produced junk labels like
            # `NetworkService/*` and `NetworkService/NetworkService):`.
            for kind, name in re.findall(
                rf"node-f/{re.escape(place)}/([A-Za-z]+)/([A-Za-z0-9_.-]+)", show
            ):
                if name in ("*",) or name.endswith("):"):
                    continue
                resources.add(f"{kind}/{name}")
        for r in sorted(resources):
            out.append(
                f'labgrid_place_resource{{place="{_esc(place)}",resource="{_esc(r)}"}} 1'
            )
        labels = f'place="{_esc(place)}"'
        if acquirer:
            labels += f',acquirer="{_esc(acquirer)}"'
        out.append(f"labgrid_place_acquired{{{labels}}} {acquired}")

    # Drift: expected places that the coordinator does not know about. A place
    # silently disappearing from the registry is exactly the failure a CLI-only
    # bench hides.
    for want in (p.strip() for p in EXPECTED if p.strip()):
        out.append(
            f'labgrid_place_expected{{place="{_esc(want)}"}} {1 if want in seen else 0}'
        )

    out.append("labgrid_exporter_scrape_ok 1")
    return out


HELP = {
    "labgrid_coordinator_up": "1 when the labgrid coordinator answered `places`.",
    "labgrid_place_present": "1 for each place registered with the coordinator.",
    "labgrid_place_acquired": "1 when a place is currently leased by someone.",
    "labgrid_place_resource": "1 per resource exposed by a place.",
    "labgrid_place_expected": "1 when an expected place is registered, 0 when missing.",
    "labgrid_exporter_scrape_ok": "1 when at least one place was read.",
}


def render() -> str:
    lines = []
    for name, help_text in HELP.items():
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} gauge")
    try:
        body = collect()
    except Exception as exc:  # never let the exporter itself 500
        print(f"[labgrid_exporter] collect failed: {exc}", file=sys.stderr)
        body = ["labgrid_exporter_scrape_ok 0", "labgrid_coordinator_up 0"]
    if not any(ln.startswith("labgrid_") for ln in body):
        body.append("labgrid_exporter_scrape_ok 0")
    return "\n".join(lines + body) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path not in ("/metrics", "/"):
            self.send_response(404)
            self.end_headers()
            return
        payload = render().encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--port", type=int, default=PORT)
    args = ap.parse_args()
    if args.once:
        real = sys.stdout
        sys.stdout = sys.stderr
        try:
            payload = render()
        finally:
            sys.stdout = real
        real.write(payload)
        return 0
    srv = HTTPServer(("0.0.0.0", args.port), Handler)
    print(f"[labgrid_exporter] :{args.port} coordinator={COORDINATOR}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
