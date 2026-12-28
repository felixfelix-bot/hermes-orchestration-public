#!/usr/bin/env python3
"""root_validate.py — prove the LLM-proxy infrastructure on ONE node (Phase U).

Checks (no production impact): the node's hermes_node_id, the local proxy
`/health` and `/v1/models`, its fips address, and whether the share/forward units
are active. Emits a JSON row for the validation matrix.

Usage: root_validate.py [--host HOST] [--port 9099] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fleet_root
except Exception:  # noqa: BLE001
    fleet_root = None

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"


def _http(url: str, timeout: int = 6) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, r.read(200).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return 0, f"error:{exc}"


def _unit_active(name: str) -> bool:
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", name],
                           capture_output=True, text=True, timeout=8)
        return r.stdout.strip() == "active"
    except Exception:
        return False


def _unit_prop(name: str, prop: str) -> str:
    try:
        r = subprocess.run(["systemctl", "--user", "show", name, "-p", prop, "--value"],
                           capture_output=True, text=True, timeout=8)
        return r.stdout.strip()
    except Exception:
        return ""


def _active_cap() -> int | None:
    """Dispatched-worker cap this node is currently advertising (heartbeat)."""
    try:
        import json as _json
        return _json.loads((BOT / "fleet_heartbeat.json").read_text()).get("active_cap")
    except Exception:
        return None


def validate(host: str, port: int) -> dict:
    st = fleet_root.status() if fleet_root else {}
    hc, _ = _http(f"http://{host}:{port}/health")
    mc, _ = _http(f"http://{host}:{port}/v1/models")
    row = {
        "node": st.get("my_node") or os.environ.get("FLEET_NODE", ""),
        "hermes_node_id": st.get("my_id", ""),
        "is_root": bool(st.get("is_root")),
        "root_node": st.get("root_node"),
        "fresh_count": st.get("fresh_count"),
        "active_cap": _active_cap(),
        "proxy_cpu_weight": _unit_prop("zai-proxy.service", "CPUWeight"),
        "local_health": hc == 200,
        "local_models": mc == 200,
        "share_active": _unit_active("router-share-forward.service"),
        "forward_active": _unit_active("router-forward.service"),
        "proxy_active": _unit_active("zai-proxy.service"),
    }
    row["ok"] = bool(row["hermes_node_id"] and row["local_health"] and row["local_models"])
    return row


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Validate proxy infra on this node")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9099)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    row = validate(args.host, args.port)
    if args.json:
        print(json.dumps(row))
    else:
        print(f"{row['node']}: ok={row['ok']} id={row['hermes_node_id'][:8]} "
              f"is_root={row['is_root']} fresh={row['fresh_count']} cap={row['active_cap']} "
              f"cpu_weight={row['proxy_cpu_weight']} health={row['local_health']} "
              f"models={row['local_models']} share={row['share_active']} forward={row['forward_active']}")
    return 0 if row["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
