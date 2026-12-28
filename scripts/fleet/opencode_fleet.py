#!/usr/bin/env python3
"""opencode_fleet.py — launch OpenCode on the fleet node with most fresh headroom.

Never opens opencode locally on the operator laptop by default. It reads the
same health telemetry as the fleet-health exporter, drops nodes whose telemetry
is stale (default 300 s) or that fail a fast SSH liveness check, ranks the rest
by headroom score, SSHes there, and starts/attaches a durable tmux (or screen)
session in the requested repo.

Commands:
  opencode_fleet.py list  [--json] [--probe]
  opencode_fleet.py pick  [--json] [--no-probe]
  opencode_fleet.py launch [--node N] [--repo PATH] [--name NAME] [--dry-run]

Exit codes: 0 ok; 2 no eligible node / blocked; 1 error.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_MAX_AGE_S = 300.0
OPCODE_BIN = "opencode"
DEFAULT_HEALTH_SOURCES = ("node-c", "node-a", "node-f", "node-d")
REMOTE_HEALTH_SCRIPT = r"""
import glob, json, os
out = {}
paths = [os.path.expanduser("~/.hermes/bot/fleet_health.json")]
paths += sorted(glob.glob(os.path.expanduser("~/.hermes/bot/peers/*.health.json")))
for p in paths:
    try:
        d = json.load(open(p))
    except Exception:
        continue
    if isinstance(d, dict) and d.get("node") and d.get("ts") is not None:
        out[str(d["node"])] = {"ts": d["ts"], "record": d, "source": "health"}
print(json.dumps(out))
"""


def _read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def load_records(bot_dir: str | os.PathLike) -> dict[str, dict[str, Any]]:
    bot = Path(bot_dir).expanduser()
    candidates: list[tuple[str, dict[str, Any], str]] = []
    skip_suffixes = (".ownership.json", ".events.json", ".jsonl")

    def add(path: Path, kind: str) -> None:
        data = _read_json(path, None)
        if not isinstance(data, dict) or not data.get("node"):
            return
        if _num(data.get("ts")) is None:
            return
        candidates.append((str(data["node"]), data, kind))

    for name, kind in (("fleet_health.json", "health"), ("fleet_heartbeat.json", "heartbeat")):
        if (bot / name).is_file():
            add(bot / name, kind)
    peers = bot / "peers"
    if peers.is_dir():
        for f in sorted(peers.glob("*.json")):
            if f.name.endswith(skip_suffixes):
                continue
            add(f, "health" if f.name.endswith(".health.json") else "heartbeat")

    best: dict[str, tuple[tuple[float, int], dict[str, Any], str]] = {}
    for node, data, kind in candidates:
        rank = (float(_num(data.get("ts")) or 0), 1 if kind == "health" else 0)
        if node not in best or rank > best[node][0]:
            best[node] = (rank, data, kind)
    return {
        node: {"record": data, "source": kind, "ts": rank[0]}
        for node, (rank, data, kind) in best.items()
    }


def merge_records(
    local: dict[str, dict[str, Any]],
    remote: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Merge record maps, keeping the newer ts per node."""
    merged = dict(local)
    for node, info in (remote or {}).items():
        cur = merged.get(node)
        if cur is None or float(info.get("ts") or 0) > float(cur.get("ts") or 0):
            merged[node] = info
    return merged


def load_remote_records(
    hosts: tuple[str, ...] | list[str] = DEFAULT_HEALTH_SOURCES,
    *,
    timeout: float = 12.0,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, dict[str, Any]]:
    """Read fleet health from the first reachable fleet node over SSH."""
    for host in hosts:
        try:
            proc = runner(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    f"ConnectTimeout={max(1, int(timeout))}",
                    "-o",
                    "StrictHostKeyChecking=accept-new",
                    host,
                    "python3 -",
                ],
                input=REMOTE_HEALTH_SCRIPT,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if proc.returncode != 0 or not (proc.stdout or "").strip():
                continue
            data = json.loads(proc.stdout)
            if isinstance(data, dict) and data:
                return data
        except Exception:  # noqa: BLE001
            continue
    return {}


def local_node_name(bot_dir: str | os.PathLike) -> str:
    bot = Path(bot_dir).expanduser()
    cfg = _read_json(bot / "fleet.json", {})
    if isinstance(cfg, dict) and cfg.get("node"):
        return str(cfg["node"])
    health = _read_json(bot / "fleet_health.json", {})
    if isinstance(health, dict) and health.get("node"):
        return str(health["node"])
    return socket.gethostname()


def probe_ssh(node: str, timeout: float = 4.0) -> bool:
    try:
        proc = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                f"ConnectTimeout={max(1, int(timeout))}",
                "-o",
                "StrictHostKeyChecking=accept-new",
                node,
                "true",
            ],
            capture_output=True,
            text=True,
            timeout=max(2.0, timeout + 2.0),
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _score(record: dict[str, Any]) -> float | None:
    hs = _num(record.get("headroom_score"))
    if hs is not None:
        return hs
    load = _num(record.get("load1_per_cpu"))
    if load is not None:
        return max(0.0, 1.0 - load)
    return None


def evaluate_nodes(
    records: dict[str, dict[str, Any]],
    *,
    now: float | None = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    exclude: set[str] | list[str] | None = None,
    local_node: str | None = None,
    reachable: dict[str, bool] | None = None,
) -> list[dict[str, Any]]:
    """Return every node with eligibility/reason, eligible first sorted by score."""
    now = float(now if now is not None else time.time())
    exclude_set = {str(x) for x in (exclude or []) if str(x)}
    local_set = {str(local_node or "localhost")}
    out: list[dict[str, Any]] = []
    for node, info in records.items():
        rec = info.get("record") or {}
        ts = float(info.get("ts") or 0)
        age = max(0.0, now - ts)
        score = _score(rec)
        item = {
            "node": node,
            "score": round(score, 3) if score is not None else None,
            "age_s": round(age, 1),
            "fresh": age <= max_age_s,
            "reachable": reachable.get(node) if reachable is not None else None,
            "load1_per_cpu": _num(rec.get("load1_per_cpu")),
            "mem_available_mb": _num(rec.get("mem_available_mb")),
            "disk_free_gb": _num(rec.get("disk_free_gb")),
            "workers": rec.get("hermes_workers"),
            "fleet_cap": rec.get("fleet_cap") or rec.get("static_cap_effective"),
            "eligible": False,
            "reason": "",
        }
        if node in local_set:
            item["reason"] = "local_node"
        elif node in exclude_set:
            item["reason"] = "excluded"
        elif not item["fresh"]:
            item["reason"] = "stale"
        elif score is None:
            item["reason"] = "no_headroom_score"
        elif reachable is not None and reachable.get(node) is False:
            item["reason"] = "unreachable"
        else:
            item["eligible"] = True
            item["reason"] = "ok"
        out.append(item)

    def sort_key(item: dict[str, Any]):
        return (
            0 if item["eligible"] else 1,
            -(item["score"] if item["score"] is not None else -999.0),
            item["load1_per_cpu"] if item["load1_per_cpu"] is not None else 999.0,
            -(item["mem_available_mb"] if item["mem_available_mb"] is not None else -1.0),
            -(item["disk_free_gb"] if item["disk_free_gb"] is not None else -1.0),
            item["node"],
        )

    out.sort(key=sort_key)
    return out


def pick_node(
    records: dict[str, dict[str, Any]],
    *,
    now: float | None = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    exclude: set[str] | list[str] | None = None,
    local_node: str | None = None,
    reachable: dict[str, bool] | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    evaluated = evaluate_nodes(
        records,
        now=now,
        max_age_s=max_age_s,
        exclude=exclude,
        local_node=local_node,
        reachable=reachable,
    )
    best = next((item for item in evaluated if item["eligible"]), None)
    return best, evaluated


def sanitize_session_name(repo: str) -> str:
    base = os.path.basename(str(repo).rstrip("/")) or "repo"
    base = re.sub(r"[^A-Za-z0-9_.-]+", "-", base).strip("-") or "repo"
    return f"oc-{base}"[:48]


def build_launch_remote_command(
    repo: str,
    session: str,
    *,
    opencode_bin: str = OPCODE_BIN,
) -> str:
    """Shell snippet run on the target node to start/attach durable opencode."""
    q_repo = shlex.quote(repo)
    q_session = shlex.quote(session)
    q_bin = shlex.quote(opencode_bin)
    return (
        f"REPO={q_repo}; SESSION={q_session}; "
        "BASE=\"$(basename \"$REPO\")\"; "
        "if [ ! -d \"$REPO\" ]; then "
        "  for base in \"$HOME/repos\" \"$HOME/worktrees\" \"$HOME\"; do "
        "    if [ -d \"$base/$BASE\" ]; then REPO=\"$base/$BASE\"; break; fi; "
        "  done; "
        "fi; "
        "if [ ! -d \"$REPO\" ]; then "
        "  echo \"opencode-fleet: repo not found on $(hostname): $REPO (tried ~/repos/$BASE, ~/worktrees/$BASE)\" >&2; "
        "  exit 2; "
        "fi; "
        f"BIN={q_bin}; "
        "if [ -x \"$HOME/.opencode/bin/opencode\" ]; then BIN=\"$HOME/.opencode/bin/opencode\"; "
        "elif command -v opencode >/dev/null 2>&1; then BIN=\"$(command -v opencode)\"; "
        "elif command -v \"$BIN\" >/dev/null 2>&1; then :; "
        "else echo \"opencode-fleet: opencode binary not found on $(hostname)\" >&2; exit 2; fi; "
        "cd \"$REPO\" || exit 2; "
        "if command -v tmux >/dev/null 2>&1; then "
        "  exec tmux new -A -s \"$SESSION\" -c \"$REPO\" \"$BIN\"; "
        "elif command -v screen >/dev/null 2>&1; then "
        "  if screen -ls | grep -q \"[0-9][0-9]*\\.$SESSION[[:space:]]\"; then "
        "    exec screen -x \"$SESSION\"; "
        "  else "
        "    screen -dmS \"$SESSION\" bash -lc \"cd '$REPO' && exec '$BIN'\"; "
        "    sleep 0.3; exec screen -x \"$SESSION\"; "
        "  fi; "
        "else "
        "  echo \"opencode-fleet: neither tmux nor screen is installed on $(hostname)\" >&2; exit 2; "
        "fi"
    )


REMOTE_BIN_CHECK = (
    "for b in \"$HOME/.opencode/bin/opencode\" /usr/bin/opencode /usr/local/bin/opencode "
    "\"$HOME/.local/bin/opencode\"; do [ -x \"$b\" ] && exit 0; done; "
    "command -v opencode >/dev/null 2>&1 && exit 0; exit 1"
)


def host_has_opencode(
    node: str,
    *,
    timeout: float = 8.0,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> bool:
    try:
        proc = runner(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", node, REMOTE_BIN_CHECK],
            capture_output=True, text=True, timeout=timeout,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def build_launch_command(
    node: str,
    repo: str,
    session: str,
    *,
    remote_command: str | None = None,
) -> list[str]:
    remote = remote_command or build_launch_remote_command(repo, session)
    return [
        "ssh",
        "-t",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        node,
        remote,
    ]


def _bot_dir(args: argparse.Namespace) -> Path:
    return Path(
        args.bot_dir or os.environ.get("HERMES_BOT_DIR", os.path.expanduser("~/.hermes/bot"))
    ).expanduser()


def _probe_map(
    evaluated: list[dict[str, Any]], probe: bool, probe_fn: Callable[[str], bool]
) -> dict[str, bool] | None:
    if not probe:
        return None
    return {item["node"]: bool(probe_fn(item["node"])) for item in evaluated}


def _print_nodes(items: list[dict[str, Any]], as_json: bool) -> None:
    if as_json:
        print(json.dumps({"nodes": items}, indent=2, sort_keys=True))
        return
    for item in items:
        mark = "OK " if item["eligible"] else "no "
        print(
            f"{mark}{item['node']:12} headroom={item['score']} age={item['age_s']}s "
            f"load={item['load1_per_cpu']} mem={item['mem_available_mb']}MB "
            f"disk={item['disk_free_gb']}GB reason={item['reason']}"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "pick", "launch"):
        p = sub.add_parser(name)
        p.add_argument("--bot-dir", default=None)
        p.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_S)
        p.add_argument("--exclude", default="")
        p.add_argument("--local-node", default=None)
        p.add_argument("--json", action="store_true")
        p.add_argument("--probe", action=argparse.BooleanOptionalAction, default=None)
        p.add_argument("--health-source", default="",
                       help="comma-separated SSH hosts to read fleet health from when local telemetry is absent")
        p.add_argument("--no-remote", action="store_true")
        if name == "launch":
            p.add_argument("--node", default=None)
            p.add_argument("--repo", default=os.getcwd())
            p.add_argument("--name", default=None)
            p.add_argument("--dry-run", action="store_true")
            p.add_argument("--check-binary", action=argparse.BooleanOptionalAction, default=True,
                           help="preflight that the target node has an opencode binary")
    args = ap.parse_args(argv)

    bot = _bot_dir(args)
    records = load_records(bot)
    local = args.local_node or local_node_name(bot)
    remote_enabled = not args.no_remote and (args.health_source or args.bot_dir is None)
    if remote_enabled:
        if args.health_source:
            sources = tuple(x.strip() for x in args.health_source.split(",") if x.strip())
        else:
            sources = tuple(h for h in DEFAULT_HEALTH_SOURCES if h != local)
        remote = load_remote_records(sources)
        records = merge_records(records, remote)
    exclude = {x.strip() for x in args.exclude.split(",") if x.strip()}
    probe = args.probe if args.probe is not None else (args.cmd in ("pick", "launch"))
    evaluated = evaluate_nodes(
        records,
        max_age_s=args.max_age,
        exclude=exclude,
        local_node=local,
    )
    if probe:
        reach = _probe_map(evaluated, True, probe_ssh)
        evaluated = evaluate_nodes(
            records,
            max_age_s=args.max_age,
            exclude=exclude,
            local_node=local,
            reachable=reach,
        )

    if args.cmd == "list":
        _print_nodes(evaluated, args.json)
        return 0

    best = next((item for item in evaluated if item["eligible"]), None)
    if args.cmd == "pick":
        if args.json:
            print(json.dumps({"pick": best, "nodes": evaluated}, indent=2, sort_keys=True))
        elif best:
            print(best["node"])
        else:
            print("no eligible fleet node", file=sys.stderr)
            for item in evaluated:
                print(f"  {item['node']}: {item['reason']} (age={item['age_s']}s)", file=sys.stderr)
        return 0 if best else 2

    # launch
    target = args.node or (best["node"] if best else None)
    if not target:
        print("opencode-fleet: no eligible fleet node; refusing to launch locally", file=sys.stderr)
        for item in evaluated:
            print(f"  {item['node']}: {item['reason']} (age={item['age_s']}s)", file=sys.stderr)
        return 2
    if args.node:
        item = next((x for x in evaluated if x["node"] == args.node), None)
        if item is None:
            print(f"opencode-fleet: unknown node {args.node}", file=sys.stderr)
            return 2
        if not item["eligible"] and not args.dry_run:
            print(
                f"opencode-fleet: node {args.node} is not eligible ({item['reason']})",
                file=sys.stderr,
            )
            return 2
    if getattr(args, "check_binary", True):
        has_bin = host_has_opencode(target)
        if not has_bin:
            print(
                f"opencode-fleet: node {target} has no opencode binary; refusing launch "
                "(converge 99-opencode-fleet on it or pass --no-check-binary)",
                file=sys.stderr,
            )
            return 2
    session = args.name or sanitize_session_name(args.repo)
    remote_cmd = build_launch_remote_command(args.repo, session)
    cmd = build_launch_command(target, args.repo, session, remote_command=remote_cmd)
    if args.json or args.dry_run:
        payload = {
            "node": target,
            "repo": args.repo,
            "session": session,
            "command": cmd,
            "dry_run": bool(args.dry_run),
        }
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(" ".join(shlex.quote(c) for c in cmd))
        return 0
    try:
        return subprocess.run(cmd).returncode
    except OSError as exc:
        print(f"opencode-fleet: launch failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
