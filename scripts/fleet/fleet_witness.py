#!/usr/bin/env python3
"""fleet_witness.py — alert-only third witness for the Hermes fleet (Phase J).

Runs on VPS2 (a host that is NOT part of the two-node fleet). It subscribes to
the shared OrangeSync fleet group, tracks how fresh each fleet node's signed
health is, and publishes a signed ``fleet-witness`` heartbeat plus a
``fleet-alert`` when a node goes silent. It holds NO freeze/kill credentials and
never actuates anything — it exists so a single node cannot silently throttle
the other and so there is an independent observer if both nodes degrade.

Deploy: ~/.fleet-witness/ on VPS2 with config.json + witness.nsec, run under
systemd. Pure stdlib; shells out to `nak` (no other deps).

Usage:
  fleet_witness.py                 # run the witness loop
  fleet_witness.py --once          # one sweep, print status, exit
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get("FLEET_WITNESS_ROOT", os.path.expanduser("~/.fleet-witness")))
CONFIG = ROOT / "config.json"
STATE = ROOT / "state.json"
DEFAULTS = {
    "relay": "wss://relay.orangesync.tech",
    "group": "1389391e-6721-4a3f-9e44-2bbd2f26ddf0",
    "nsec_path": "~/.fleet-witness/witness.nsec",
    "nodes": ["node-a", "node-b"],
    "stale_s": 900,
    "interval_s": 120,
}
_NAK_CANDIDATES = ["/usr/local/bin/nak", "/usr/bin/nak", os.path.expanduser("~/.local/bin/nak")]
NAK = next((c for c in _NAK_CANDIDATES if Path(c).exists()), "nak")
_last_seen: dict[str, float] = {}
_lock = threading.Lock()


def log(*p) -> None:
    print("[fleet-witness]", *p, flush=True)


def cfg() -> dict:
    d = dict(DEFAULTS)
    try:
        d.update(json.loads(CONFIG.read_text()))
    except Exception:
        pass
    return d


def nsec() -> str:
    return Path(os.path.expanduser(cfg()["nsec_path"])).read_text().strip()


def publish(c: dict, content: dict, tag: str) -> bool:
    args = [NAK, "event", "-k", "9", "-c", json.dumps(content, separators=(",", ":")),
            "-t", f"h={c['group']}", "-t", "client=hermes-fleet",
            "-t", f"t={tag}", "--sec", nsec(), "--auth", c["relay"]]
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=45)
        return "success" in (r.stdout + r.stderr)
    except Exception:
        return False


def poll(c: dict) -> int:
    """One-shot query for the latest fleet-health events; update _last_seen."""
    since = int(time.time()) - max(3600, int(c.get("stale_s", 900)) * 4)
    args = [NAK, "req", "--auth", "--sec", nsec(), "-k", "9",
            "-t", f"h={c['group']}", "-t", "t=fleet-health",
            "--limit", "200", c["relay"]]
    n = 0
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except Exception as exc:  # noqa: BLE001
        log("poll error:", exc)
        return 0
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
            node = json.loads(ev.get("content") or "{}").get("node")
        except Exception:
            continue
        if not node:
            continue
        with _lock:
            _last_seen[node] = max(_last_seen.get(node, 0),
                                   float(ev.get("created_at", time.time())))
        n += 1
    return n


def sweep(c: dict, do_publish: bool) -> dict:
    now = time.time()
    with _lock:
        seen = dict(_last_seen)
    nodes = {}
    alerts = []
    for n in c["nodes"]:
        age = int(now - seen[n]) if n in seen else None
        stale = age is None or age > c["stale_s"]
        nodes[n] = {"age_s": age, "stale": stale}
        if stale:
            alerts.append(n)
    result = {"type": "fleet-witness", "witness": "vps2",
              "ts": int(now), "iso": datetime.now(timezone.utc).isoformat(),
              "nodes": nodes, "alerts": alerts}
    if do_publish:
        publish(c, result, "fleet-witness")
        if alerts:
            publish(c, {"type": "fleet-alert", "witness": "vps2", "ts": int(now),
                        "silent_nodes": alerts, "nodes": nodes}, "fleet-alert")
    return result


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)
    c = cfg()
    if args.once:
        poll(c)
        print(json.dumps(sweep(c, do_publish=False), indent=1))
        return 0
    log(f"witness watching {c['nodes']} on {c['relay']} "
        f"(stale>{c['stale_s']}s, every {c['interval_s']}s)")
    try:
        while True:
            got = poll(c)
            res = sweep(c, do_publish=True)
            with _lock:
                STATE.write_text(json.dumps(res, indent=1))
            if res["alerts"]:
                log(f"STALE (poll got {got} events):", res["alerts"])
            time.sleep(c["interval_s"])
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
