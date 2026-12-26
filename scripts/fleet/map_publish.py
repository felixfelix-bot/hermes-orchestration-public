#!/usr/bin/env python3
"""map_publish.py — the Hermes root distributes the fleet maps to peers (W2.4).

The root node serves `~/.hermes/bot/fleet_map/{public_boards,private_offload_boards,
local_only_boards}.json` to every peer over the existing SSH trust (LAN → FIPS →
NetBird), so gh-less laptops never need to classify and never fail closed.

Idempotent: publishes only when the map content changes, or after `--throttle`
seconds. `--force` overrides.

Usage: map_publish.py [--source DIR] [--force] [--throttle 1800] [--json]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fleet_heartbeat as fh  # reuse peer transport (push/ssh/order)
except Exception:  # noqa: BLE001
    fh = None

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
DEFAULT_SRC = HERMES / "bot" / "fleet_map"
MAP_FILES = ["public_boards.json", "private_offload_boards.json", "local_only_boards.json",
             # 2026-10-09: the classifier's per-board map + repo-URL union are needed
             # by materialize_private_boards.py on the worker nodes. Without them a
             # gh-less laptop cannot materialize its board repos ("no
             # private_boards.json"), so offload never becomes productive.
             "private_boards.json", "repos.json"]
MARKER = DEFAULT_SRC / ".published"


def _hash(files: list[tuple[str, str]]) -> str:
    h = hashlib.sha256()
    for name, content in files:
        h.update(name.encode())
        h.update(content.encode())
    return h.hexdigest()[:16]


def collect(src: Path) -> list[tuple[str, str]]:
    out = []
    for name in MAP_FILES:
        p = src / name
        if p.exists():
            out.append((name, p.read_text()))
    return out


def should_publish(src: Path, throttle: int, force: bool) -> tuple[bool, str]:
    files = collect(src)
    if not files:
        return False, "no maps"
    digest = _hash(files)
    try:
        m = json.loads((src / ".published").read_text())
    except Exception:
        m = {}
    if force:
        return True, digest
    if m.get("sha") == digest and (time.time() - float(m.get("ts", 0))) < throttle:
        return False, digest
    return True, digest


def publish(src: Path, throttle: int = 1800, force: bool = False) -> dict:
    go, digest = should_publish(src, throttle, force)
    if not go:
        return {"published": False, "reason": "unchanged", "sha": digest}
    files = collect(src)
    if fh is None:
        return {"published": False, "reason": "no transport", "sha": digest}
    node, role, peers, caps = fh.load_config()
    extras = [(f"fleet_map/{name}", content) for name, content in files]
    # ensure the remote fleet_map dir exists, then write each file
    results = {}
    for peer in peers:
        name = peer.get("name") or peer.get("host") or "peer"
        user = peer.get("user", "fleet")
        ssh = fh._ssh_base(peer.get("key"))
        ok = False
        for host in fh._peer_hosts(peer, {}):
            remote = f"{user}@{host}"
            try:
                subprocess.run(ssh + [remote, "mkdir -p ~/.hermes/bot/fleet_map"],
                               timeout=12, capture_output=True)
                good = True
                for fname, content in extras:
                    r = subprocess.run(ssh + [remote, f"cat > ~/.hermes/bot/{fname}"],
                                       input=content, text=True, timeout=20)
                    if r.returncode != 0:
                        good = False
                        break
                if good:
                    ok = True
                    break
            except Exception:
                continue
        results[name] = ok
    try:
        (src / ".published").write_text(json.dumps({"sha": digest, "ts": int(time.time())}))
    except OSError:
        pass
    return {"published": True, "sha": digest, "peers": results}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Root map distribution (W2.4)")
    ap.add_argument("--source", default=str(DEFAULT_SRC))
    ap.add_argument("--throttle", type=int, default=1800)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rep = publish(Path(args.source), args.throttle, args.force)
    print(json.dumps(rep) if args.json else f"map_publish: {rep}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
