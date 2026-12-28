#!/usr/bin/env python3
"""opencode_sessions.py — discover and on-demand import fleet OpenCode sessions.

Every fleet node writes a sanitized index to the same filesystem path:
  ~/.local/share/opencode/session-index/sessions.json

`list` reads the local index plus each peer's index over FIPS SSH. `import`
runs `opencode session export` on the owner node and `opencode session import`
locally (only on demand; never copies opencode.db).

Usage:
  opencode_sessions.py list [--json] [--query TEXT] [--nodes a,b,c]
  opencode_sessions.py import SESSION_ID [--from NODE] [--directory DIR] [--dry-run]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

DEFAULT_REMOTE_INDEX = "~/.local/share/opencode/session-index/sessions.json"
DEFAULT_LOCAL_INDEX = Path.home() / ".local/share/opencode/session-index/sessions.json"
DEFAULT_TIMEOUT = 15


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_nodes(bot_dir: Path) -> list[str]:
    for name in ("placement.json", "nodes.json"):
        data = _read_json(bot_dir / name)
        if not isinstance(data, dict):
            continue
        caps = data.get("node_capabilities")
        if isinstance(caps, dict) and caps:
            return sorted(str(k) for k in caps)
        raw = data.get("nodes") or []
        out = []
        for item in raw:
            if isinstance(item, dict) and item.get("id"):
                out.append(str(item["id"]))
            elif isinstance(item, str):
                out.append(item)
        if out:
            return sorted(out)
    return []


def build_list_remote_command(remote_index: str = DEFAULT_REMOTE_INDEX) -> str:
    return f"cat {remote_index} 2>/dev/null || true"


def query_node(
    node: str,
    *,
    remote_index: str = DEFAULT_REMOTE_INDEX,
    timeout: int = DEFAULT_TIMEOUT,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, Any]:
    cmd = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=2",
        node,
        build_list_remote_command(remote_index),
    ]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return {"node": node, "ok": False, "error": (proc.stderr or "empty").strip()[:200], "sessions": []}
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            return {"node": node, "ok": False, "error": "index_not_object", "sessions": []}
        sessions = data.get("sessions")
        if not isinstance(sessions, list):
            sessions = []
        return {"node": data.get("node") or node, "ok": True, "error": "", "sessions": sessions}
    except Exception as exc:  # noqa: BLE001
        return {"node": node, "ok": False, "error": f"{type(exc).__name__}: {exc}", "sessions": []}


def query_nodes(
    nodes: list[str],
    *,
    remote_index: str = DEFAULT_REMOTE_INDEX,
    timeout: int = DEFAULT_TIMEOUT,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    max_workers: int = 8,
) -> list[dict[str, Any]]:
    if not nodes:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(query_node, node, remote_index=remote_index, timeout=timeout, runner=runner)
            for node in nodes
        ]
        return [f.result() for f in futs]


def merge_entries(
    local: dict[str, Any] | None,
    peer_results: list[dict[str, Any]],
    *,
    query: str = "",
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    q = (query or "").strip().lower()
    sources = []
    if isinstance(local, dict):
        sources.append(
            {
                "node": local.get("node") or socket.gethostname(),
                "ok": True,
                "sessions": local.get("sessions") if isinstance(local.get("sessions"), list) else [],
            }
        )
    sources.extend(peer_results or [])
    for source in sources:
        for sess in source.get("sessions") or []:
            if not isinstance(sess, dict) or not sess.get("id"):
                continue
            sid = str(sess["id"])
            node = str(sess.get("node") or source.get("node") or "unknown")
            if (node, sid) in seen:
                continue
            seen.add((node, sid))
            row = {
                "id": sid,
                "node": node,
                "title": sess.get("title") or "",
                "directory": sess.get("directory") or "",
                "time_created": sess.get("time_created"),
                "time_updated": sess.get("time_updated"),
                "message_count": sess.get("message_count"),
                "tokens_input": sess.get("tokens_input"),
                "tokens_output": sess.get("tokens_output"),
                "cost": sess.get("cost"),
                "archived": bool(sess.get("archived")),
            }
            if q and q not in (
                f"{row['id']} {row['title']} {row['directory']} {row['node']}".lower()
            ):
                continue
            entries.append(row)
    entries.sort(
        key=lambda r: (r.get("time_updated") or 0, r.get("node") or "", r.get("id") or ""),
        reverse=True,
    )
    return entries


def build_export_command(node: str, session_id: str) -> list[str]:
    remote = (
        'BIN="$HOME/.opencode/bin/opencode"; '
        'if [ ! -x "$BIN" ]; then BIN="$(command -v opencode 2>/dev/null || true)"; fi; '
        'if [ -z "$BIN" ]; then echo "opencode not installed" >&2; exit 127; fi; '
        f'"$BIN" session export {shlex.quote(session_id)}'
    )
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=accept-new",
        node,
        remote,
    ]


def build_import_command(
    file_path: str,
    directory: str | None = None,
    opencode_bin: str | None = None,
) -> list[str]:
    binary = opencode_bin or shutil.which("opencode") or str(
        Path.home() / ".opencode/bin/opencode"
    )
    cmd = [binary, "session", "import"]
    if directory:
        cmd += ["--directory", directory]
    cmd.append(file_path)
    return cmd


def import_session(
    session_id: str,
    *,
    merged: list[dict[str, Any]],
    from_node: str | None = None,
    directory: str | None = None,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> dict[str, Any]:
    candidates = [r for r in merged if r.get("id") == session_id and (
        from_node is None or r.get("node") == from_node
    )]
    if not candidates:
        return {"ok": False, "error": f"session {session_id} not found in merged index"}
    entry = candidates[0]
    node = entry["node"]
    export_cmd = build_export_command(node, session_id)
    import_cmd_template = build_import_command("<export.json>", directory)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "session": session_id,
            "from_node": node,
            "directory": directory,
            "export_command": export_cmd,
            "import_command": import_cmd_template,
        }
    try:
        exported = runner(export_cmd, capture_output=True, text=True, timeout=120)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"export failed: {type(exc).__name__}: {exc}"}
    if exported.returncode != 0 or not (exported.stdout or "").strip():
        return {
            "ok": False,
            "error": "export failed",
            "returncode": exported.returncode,
            "stderr": (exported.stderr or "")[-1000:],
        }
    tmp_dir = Path(os.environ.get("TMPDIR", "/tmp"))
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"opencode-import-{session_id}.json"
    tmp.write_text(exported.stdout, encoding="utf-8")
    import_cmd = build_import_command(str(tmp), directory)
    try:
        imported = runner(import_cmd, capture_output=True, text=True, timeout=120)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return {
        "ok": imported.returncode == 0,
        "session": session_id,
        "from_node": node,
        "directory": directory,
        "import_command": import_cmd,
        "returncode": imported.returncode,
        "stderr": (imported.stderr or "")[-1000:],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--bot-dir", default=os.environ.get(
        "HERMES_BOT_DIR", os.path.expanduser("~/.hermes/bot")
    ))
    ap.add_argument("--local-index", default=str(DEFAULT_LOCAL_INDEX))
    ap.add_argument("--remote-index", default=DEFAULT_REMOTE_INDEX)
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    lst = sub.add_parser("list")
    lst.add_argument("--json", action="store_true")
    lst.add_argument("--query", default="")
    lst.add_argument("--nodes", default="")
    imp = sub.add_parser("import")
    imp.add_argument("session_id")
    imp.add_argument("--from", dest="from_node", default=None)
    imp.add_argument("--directory", default=None)
    imp.add_argument("--dry-run", action="store_true")
    imp.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    bot = Path(args.bot_dir).expanduser()
    local = _read_json(Path(args.local_index).expanduser())
    local_node = None
    if isinstance(local, dict):
        local_node = local.get("node")
    if args.cmd == "list":
        if args.nodes:
            nodes = [n.strip() for n in args.nodes.split(",") if n.strip()]
        else:
            nodes = load_nodes(bot)
        nodes = [n for n in nodes if n != local_node]
        peer_results = query_nodes(
            nodes, remote_index=args.remote_index, timeout=args.timeout
        )
        merged = merge_entries(local, peer_results, query=args.query)
        if args.json:
            print(json.dumps({
                "sessions": merged,
                "peers": [{"node": p["node"], "ok": p["ok"], "error": p["error"]}
                          for p in peer_results],
            }, indent=2, sort_keys=True))
        else:
            for row in merged:
                updated = row.get("time_updated") or 0
                print(
                    f"{row['node']:12} {row['id']:24} updated={updated} "
                    f"msgs={row.get('message_count')} title={row['title'][:80]} "
                    f"dir={row['directory']}"
                )
            for p in peer_results:
                if not p["ok"]:
                    print(f"  ! {p['node']}: {p['error']}", file=sys.stderr)
        return 0

    nodes = load_nodes(bot)
    nodes = [n for n in nodes if n != local_node]
    peer_results = query_nodes(nodes, remote_index=args.remote_index, timeout=args.timeout)
    merged = merge_entries(local, peer_results)
    result = import_session(
        args.session_id,
        merged=merged,
        from_node=args.from_node,
        directory=args.directory,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
