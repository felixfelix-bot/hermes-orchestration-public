#!/usr/bin/env python3
"""opencode_remote.py — durable per-node `opencode serve` + SSH-forwarded attach.

`serve` starts (idempotently) `opencode serve --hostname 127.0.0.1 --port PORT`
inside a durable tmux (or screen) session on the target node. It never exposes
the server beyond loopback.

`attach` ensures the remote server exists, opens a local SSH port forward, and
runs `opencode attach http://127.0.0.1:<local_port>`; the SSH tunnel is closed
when the client exits.

Usage:
  opencode_remote.py serve  --node node-f [--port 4096] [--dry-run] [--json]
  opencode_remote.py attach --node node-f [--port 4096] [--local-port 4096] [--dry-run] [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_PORT = 4096


def _opencode_bin_expr() -> str:
    return (
        'BIN="$HOME/.opencode/bin/opencode"; '
        'if [ ! -x "$BIN" ]; then BIN="$(command -v opencode 2>/dev/null || true)"; fi; '
        'if [ -z "$BIN" ]; then echo "opencode not installed" >&2; exit 127; fi'
    )


def build_serve_remote_command(port: int = DEFAULT_PORT) -> str:
    session = f"oc-serve-{int(port)}"
    return (
        f"PORT={int(port)}; SESSION={shlex.quote(session)}; "
        f"{_opencode_bin_expr()}; "
        'if ss -ltn 2>/dev/null | grep -q ":$PORT "; then echo "ready"; exit 0; fi; '
        'if command -v tmux >/dev/null 2>&1; then '
        '  tmux new-session -d -s "$SESSION" -c "$HOME" "$BIN" serve --hostname 127.0.0.1 --port "$PORT" 2>/dev/null || true; '
        'elif command -v screen >/dev/null 2>&1; then '
        '  screen -dmS "$SESSION" "$BIN" serve --hostname 127.0.0.1 --port "$PORT" 2>/dev/null || true; '
        'else echo "neither tmux nor screen installed" >&2; exit 2; fi; '
        'i=0; while [ "$i" -lt 20 ]; do '
        '  if ss -ltn 2>/dev/null | grep -q ":$PORT "; then echo "ready"; exit 0; fi; '
        '  sleep 0.5; i=$((i+1)); '
        'done; echo "opencode serve did not start on 127.0.0.1:$PORT" >&2; exit 1'
    )


def build_ssh_argv(node: str, remote_command: str, *, tty: bool = False) -> list[str]:
    argv = ["ssh"]
    if tty:
        argv.append("-t")
    argv += [
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=accept-new",
        node,
        remote_command,
    ]
    return argv


def build_tunnel_argv(node: str, local_port: int, remote_port: int) -> list[str]:
    return [
        "ssh",
        "-N",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        "-L",
        f"127.0.0.1:{int(local_port)}:127.0.0.1:{int(remote_port)}",
        node,
    ]


def build_attach_client_command(
    local_port: int, opencode_bin: str | None = None
) -> list[str]:
    binary = opencode_bin or os.path.expanduser("~/.opencode/bin/opencode")
    if not os.path.exists(binary):
        binary = "opencode"
    return [binary, "attach", f"http://127.0.0.1:{int(local_port)}"]


def _wait_port(host: str, port: int, timeout: float = 8.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, int(port)), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def _ensure_serve(node: str, port: int, dry_run: bool) -> subprocess.CompletedProcess:
    remote = build_serve_remote_command(port)
    cmd = build_ssh_argv(node, remote)
    if dry_run:
        return subprocess.CompletedProcess(cmd, 0, "dry-run\n", "")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60)


def attach(
    node: str,
    *,
    port: int = DEFAULT_PORT,
    local_port: int | None = None,
    dry_run: bool = False,
    opencode_bin: str | None = None,
    wait_timeout: float = 8.0,
) -> dict:
    local_port = int(local_port or port)
    serve = _ensure_serve(node, port, dry_run)
    tunnel_cmd = build_tunnel_argv(node, local_port, port)
    client_cmd = build_attach_client_command(local_port, opencode_bin)
    result = {
        "ok": serve.returncode == 0,
        "node": node,
        "remote_port": port,
        "local_port": local_port,
        "serve_command": build_ssh_argv(node, build_serve_remote_command(port)),
        "tunnel_command": tunnel_cmd,
        "client_command": client_cmd,
        "dry_run": dry_run,
    }
    if dry_run:
        return result
    if serve.returncode != 0:
        result["error"] = (serve.stderr or serve.stdout or "serve failed").strip()[:300]
        return result
    tunnel = subprocess.Popen(tunnel_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        if not _wait_port("127.0.0.1", local_port, timeout=wait_timeout):
            result["ok"] = False
            result["error"] = f"tunnel did not open 127.0.0.1:{local_port}"
            return result
        client = subprocess.run(client_cmd)
        result["client_returncode"] = client.returncode
        result["ok"] = client.returncode == 0
    finally:
        tunnel.terminate()
        try:
            tunnel.wait(timeout=5)
        except subprocess.TimeoutExpired:
            tunnel.kill()
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("serve", "attach"):
        p = sub.add_parser(name)
        p.add_argument("--node", required=True)
        p.add_argument("--port", type=int, default=DEFAULT_PORT)
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--json", action="store_true")
        if name == "attach":
            p.add_argument("--local-port", type=int, default=None)
    args = ap.parse_args(argv)
    if args.cmd == "serve":
        cmd = build_ssh_argv(args.node, build_serve_remote_command(args.port))
        if args.dry_run:
            payload = {"node": args.node, "port": args.port, "command": cmd, "dry_run": True}
            print(json.dumps(payload, indent=2, sort_keys=True) if args.json
                  else " ".join(shlex.quote(c) for c in cmd))
            return 0
        proc = _ensure_serve(args.node, args.port, False)
        if args.json:
            print(json.dumps({"node": args.node, "port": args.port,
                              "ok": proc.returncode == 0, "returncode": proc.returncode,
                              "stdout": proc.stdout, "stderr": proc.stderr}, indent=2, sort_keys=True))
        else:
            print(proc.stdout or proc.stderr, end="")
        return proc.returncode
    result = attach(
        args.node,
        port=args.port,
        local_port=args.local_port,
        dry_run=args.dry_run,
    )
    if args.json or args.dry_run:
        print(json.dumps(result, indent=2, sort_keys=True))
    elif result.get("ok"):
        print(f"attached to {args.node} on 127.0.0.1:{result['local_port']}")
    else:
        print(f"attach failed: {result.get('error')}", file=sys.stderr)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
