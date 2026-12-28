#!/usr/bin/env python3
"""coordinator_client.py — node-side heartbeat + lease client.

Usage:
  coordinator_client.py heartbeat [--server URL]
  coordinator_client.py lease --board B --task T [--priority N] [--tokens N]
  coordinator_client.py status [--server URL]
  coordinator_client.py renew LEASE_ID
  coordinator_client.py release LEASE_ID
  coordinator_client.py promote

The server defaults to $COORDINATOR_SERVER or http://node-f.fips:9110.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
FIT = BOT / "fleet_fit.json"
HEARTBEAT = BOT / "fleet_heartbeat.json"
BOARD_REPOS = BOT / "board_repos.json"
NETWORK_MAP = BOT / "node_network.yaml"
SERVER = os.environ.get("COORDINATOR_SERVER", "http://node-f.fips:9110")
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _local_chain(board: str, task_id: str) -> dict | None:
    """Compute the active chain from THIS node's live board (for lease-json)."""
    try:
        import fleet_coordinator as fc
        root = os.environ.get("KANBAN_BOARDS_ROOT") or str(
            HERMES / "kanban" / "boards")
        chain = fc.chain_for_board(board, task_id, board_root=Path(root))
        return chain if chain and not chain.get("error") else None
    except Exception:
        return None


def _yaml(path: Path) -> dict:
    try:
        import yaml
        data = yaml.safe_load(path.read_text()) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read(path: Path, default):
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else default
    except Exception:
        return default


def _post(server: str, path: str, payload: dict | None = None,
          timeout: float = 8.0) -> dict:
    url = server.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{url} -> HTTP {exc.code}: {exc.read()[:300].decode()}")
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"{url} -> {type(exc).__name__}: {exc}")


def collect() -> dict:
    fit = _read(FIT, {})
    hb = _read(HEARTBEAT, {})
    node = str(fit.get("node") or hb.get("node") or socket.gethostname()).lower()
    cpu = int(hb.get("nproc") or os.cpu_count() or 1)
    load1 = float(hb.get("load1") or 0.0)
    try:
        load1 = float(open("/proc/loadavg").read().split()[0]) or load1
    except Exception:
        pass
    mem_mb = int(hb.get("mem_available_mb") or 0)
    try:
        info = {}
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1)
            info[k] = int(v.strip().split()[0])
        mem_mb = info.get("MemAvailable", 0) // 1024
    except Exception:
        pass
    try:
        disk = int(shutil.disk_usage(str(Path.home())).free / (1024 ** 3))
    except Exception:
        disk = int(hb.get("disk_free_gb") or 0)
    running = int(hb.get("hermes_workers") or 0)
    try:
        out = subprocess.run(["pgrep", "-fc", "work kanban task"],
                             capture_output=True, text=True, timeout=5)
        running = max(running, int((out.stdout or "0").strip() or 0))
    except Exception:
        pass
    cap = int(fit.get("max_workers") or fit.get("fleet_max_workers")
              or hb.get("fleet_cap") or 2)
    capabilities = []
    for key in ("capabilities", "languages", "prefer_classes"):
        val = fit.get(key)
        if isinstance(val, list):
            capabilities.extend(str(x) for x in val)
    warm = fit.get("repos") if isinstance(fit.get("repos"), list) else []
    network = (os.environ.get("COORDINATOR_NETWORK")
               or _yaml(NETWORK_MAP).get(node)
               or fit.get("network") or "metered")
    protected = [x for x in (os.environ.get("COORDINATOR_PROTECTED") or "").split(",")
                 if x]
    return {"node": node, "ts": time.time(), "network": network, "cpu": cpu,
            "load1": load1, "mem_available_mb": mem_mb,
            "disk_free_gb": disk, "running": running, "cap": cap,
            "capabilities": sorted(set(capabilities)),
            "warm_repos": warm, "protected": protected}


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Fleet coordinator client")
    ap.add_argument("command", choices=("heartbeat", "lease", "lease-json",
                                        "status", "renew", "release", "promote"))
    ap.add_argument("--server", default=SERVER)
    ap.add_argument("--board", default=None)
    ap.add_argument("--task", default=None)
    ap.add_argument("--priority", type=int, default=2)
    ap.add_argument("--tokens", type=int, default=0)
    ap.add_argument("--disk-gb", type=float, default=None)
    ap.add_argument("--mem-mb", type=float, default=None)
    ap.add_argument("--network", default="auto")
    ap.add_argument("--affinity", default="")
    ap.add_argument("--repo", default="")
    ap.add_argument("--ttl", type=float, default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.command == "heartbeat":
        payload = collect()
        out = _post(args.server, "/v1/heartbeat", payload)
    elif args.command == "status":
        out = _post(args.server, "/v1/status")
    elif args.command == "promote":
        out = _post(args.server, "/v1/promote", {})
    elif args.command == "renew":
        if not args.task:
            ap.error("renew requires --task LEASE_ID")
        out = _post(args.server, f"/v1/lease/{args.task}/renew",
                    {"ttl_s": args.ttl} if args.ttl else {})
    elif args.command == "release":
        if not args.task:
            ap.error("release requires --task LEASE_ID")
        out = _post(args.server, f"/v1/lease/{args.task}/release", {})
    elif args.command == "lease-json":
        try:
            payload = json.loads(sys.stdin.read() or "{}")
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"invalid JSON on stdin: {exc}")
        if not isinstance(payload, dict):
            raise SystemExit("lease-json expects a JSON object")
        out = _post(args.server, "/v1/lease", payload)
    else:
        if not args.board or not args.task:
            ap.error("lease requires --board and --task")
        repo = args.repo
        if not repo:
            try:
                repo = (_read(BOARD_REPOS, {}) or {}).get(args.board, "")
            except Exception:
                repo = ""
        payload = {"board": args.board, "task_id": args.task,
                   "priority": args.priority, "tokens": args.tokens,
                   "network": args.network, "affinity": args.affinity,
                   "repo": repo}
        chain = _local_chain(args.board, args.task)
        if chain:
            payload["chain"] = chain
        if args.disk_gb is not None:
            payload["disk_gb"] = args.disk_gb
        if args.mem_mb is not None:
            payload["mem_mb"] = args.mem_mb
        if args.ttl is not None:
            payload["ttl_s"] = args.ttl
        out = _post(args.server, "/v1/lease", payload)
    print(json.dumps(out, indent=1, default=str) if args.json else
          json.dumps(out, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
