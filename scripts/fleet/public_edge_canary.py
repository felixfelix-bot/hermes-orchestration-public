#!/usr/bin/env python3
"""public_edge_canary.py — probe public dashboard reachability per origin.

For every configured URL target this records the exact failing hop:
DNS -> TCP -> TLS (for https) -> HTTP status, plus latency. It writes:

  ~/.hermes/bot/public_edge_canary.json   full structured result
  ~/.hermes/bot/public_edge_canary.prom   Prometheus textfile metrics
  ~/.hermes/bot/public_edge_route.json    the best target/URL to use now

Automatic fallback: targets are tried in order. If the primary (direct) target
fails and a fallback target passes, the route file records the fallback as
preferred_url; consumers (bond-dashboard / launcher) use it. The canary never
rewrites host routes or firewall rules silently.

Usage:
  public_edge_canary.py --node node-f \
    --target direct=https://bond.orangesync.tech/api/dashboards/uid/hermes-fleet-health \
    [--target fallback=http://127.0.0.1:3000/api/dashboards/uid/hermes-fleet-health]
  public_edge_canary.py --json --no-write ...
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import socket
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_URL = "https://bond.orangesync.tech/api/dashboards/uid/hermes-fleet-health"
STATUS_RE = re.compile(rb"^HTTP/\d(?:\.\d)?\s+(\d{3})")
DEFAULT_TIMEOUT = 5.0


def parse_targets(specs: list[str]) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for idx, spec in enumerate(specs):
        if "=" in spec:
            name, url = spec.split("=", 1)
            name = name.strip() or f"target{idx + 1}"
            url = url.strip()
        else:
            name, url = ("direct" if idx == 0 else f"target{idx + 1}"), spec.strip()
        if url:
            targets.append((name, url))
    return targets


def probe_target(url: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Probe one URL. Never raises: failures are recorded fields, not exceptions."""
    parsed = urlsplit(url)
    scheme = (parsed.scheme or "http").lower()
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    started = time.monotonic()
    result: dict = {
        "url": url,
        "scheme": scheme,
        "host": host,
        "port": port,
        "dns_ok": False,
        "addresses": [],
        "tcp_ok": False,
        "tls_ok": None,
        "http_ok": False,
        "http_code": None,
        "ok": False,
        "latency_ms": 0.0,
        "error": "",
    }
    sock = None
    try:
        if not host:
            result["error"] = "invalid_url_no_host"
            return _finish(result, started)
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            addrs = []
            for info in infos:
                addr = info[4][0]
                if addr not in addrs:
                    addrs.append(addr)
            result["addresses"] = addrs
            result["dns_ok"] = bool(addrs)
        except OSError as exc:
            result["error"] = f"dns: {type(exc).__name__}: {exc}"
            return _finish(result, started)

        try:
            sock = socket.create_connection((host, port), timeout=timeout)
            sock.settimeout(timeout)
            result["tcp_ok"] = True
        except OSError as exc:
            result["error"] = f"tcp: {type(exc).__name__}: {exc}"
            return _finish(result, started)

        if scheme == "https":
            try:
                ctx = ssl.create_default_context()
                sock = ctx.wrap_socket(sock, server_hostname=host)
                result["tls_ok"] = True
            except (ssl.SSLError, OSError) as exc:
                result["tls_ok"] = False
                result["error"] = f"tls: {type(exc).__name__}: {exc}"
                return _finish(result, started)
        else:
            result["tls_ok"] = True

        try:
            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                "User-Agent: hermes-public-edge-canary/1\r\n"
                "Accept: */*\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii", "replace")
            sock.sendall(request)
            buf = b""
            while len(buf) < 4096 and b"\n" not in buf:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0].strip()
            match = STATUS_RE.match(line)
            if not match:
                result["error"] = f"http: malformed status line {line[:80]!r}"
                return _finish(result, started)
            code = int(match.group(1))
            result["http_code"] = code
            result["http_ok"] = 200 <= code < 400
            if not result["http_ok"]:
                result["error"] = f"http: status {code}"
        except (OSError, http.client.HTTPException) as exc:
            result["error"] = f"http: {type(exc).__name__}: {exc}"
            return _finish(result, started)

        result["ok"] = bool(
            result["dns_ok"] and result["tcp_ok"] and result["tls_ok"] and result["http_ok"]
        )
        return _finish(result, started)
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _finish(result: dict, started: float) -> dict:
    result["latency_ms"] = round((time.monotonic() - started) * 1000.0, 2)
    return result


def evaluate(node: str, targets: list[tuple[str, str]], timeout: float = DEFAULT_TIMEOUT,
             now: float | None = None) -> dict:
    results: dict[str, dict] = {}
    preferred_name = ""
    preferred_url = ""
    for name, url in targets:
        res = probe_target(url, timeout=timeout)
        results[name] = res
        if res["ok"] and not preferred_name:
            preferred_name, preferred_url = name, url
    primary = targets[0][0] if targets else ""
    if not preferred_name:
        reason = "all_targets_failed"
    elif preferred_name == primary:
        reason = "primary_ok"
    else:
        reason = f"fallback_selected:{preferred_name}"
    return {
        "schema": 1,
        "node": node,
        "ts": int(now if now is not None else time.time()),
        "targets": results,
        "primary": primary,
        "ok": bool(preferred_name),
        "preferred_target": preferred_name,
        "preferred_url": preferred_url,
        "reason": reason,
    }


def _esc(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _num(value) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return None


def render_metrics(state: dict) -> str:
    node = _esc(state.get("node", "unknown"))
    lines = [
        "# HELP hermes_public_edge_canary_ok 1 when the target answered a valid HTTP response",
        "# TYPE hermes_public_edge_canary_ok gauge",
    ]
    for name, res in sorted((state.get("targets") or {}).items()):
        lbl = f'node="{node}",target="{_esc(name)}"'
        lines.append(f"hermes_public_edge_canary_ok{{{lbl}}} {1 if res.get('ok') else 0}")
    lines += [
        "# HELP hermes_public_edge_canary_hop_ok 1 when a probe hop succeeded",
        "# TYPE hermes_public_edge_canary_hop_ok gauge",
    ]
    for name, res in sorted((state.get("targets") or {}).items()):
        lbl = f'node="{node}",target="{_esc(name)}"'
        for hop in ("dns", "tcp", "tls", "http"):
            val = res.get(f"{hop}_ok")
            if val is None:
                continue
            lines.append(f'hermes_public_edge_canary_hop_ok{{{lbl},hop="{hop}"}} {1 if val else 0}')
    lines += [
        "# HELP hermes_public_edge_canary_latency_ms Probe latency in milliseconds",
        "# TYPE hermes_public_edge_canary_latency_ms gauge",
    ]
    for name, res in sorted((state.get("targets") or {}).items()):
        lbl = f'node="{node}",target="{_esc(name)}"'
        val = _num(res.get("latency_ms"))
        if val is not None:
            lines.append(f"hermes_public_edge_canary_latency_ms{{{lbl}}} {val}")
    lines += [
        "# HELP hermes_public_edge_canary_http_code Last HTTP status code",
        "# TYPE hermes_public_edge_canary_http_code gauge",
    ]
    for name, res in sorted((state.get("targets") or {}).items()):
        code = res.get("http_code")
        if code is not None:
            lines.append(
                f'hermes_public_edge_canary_http_code{{node="{node}",target="{_esc(name)}"}} {int(code)}'
            )
    lines += [
        "# HELP hermes_public_edge_canary_preferred_ok 1 when a preferred target is usable",
        "# TYPE hermes_public_edge_canary_preferred_ok gauge",
        f'hermes_public_edge_canary_preferred_ok{{node="{node}"}} {1 if state.get("ok") else 0}',
        "# HELP hermes_public_edge_canary_preferred_target Target name chosen for use",
        "# TYPE hermes_public_edge_canary_preferred_target gauge",
    ]
    for name in sorted((state.get("targets") or {})):
        lines.append(
            f'hermes_public_edge_canary_preferred_target{{node="{node}",target="{_esc(name)}"}} '
            f'{1 if name == state.get("preferred_target") else 0}'
        )
    return "\n".join(lines) + "\n"


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_outputs(state: dict, output_dir: str | os.PathLike) -> dict[str, str]:
    out = Path(output_dir).expanduser()
    files = {
        "canary_json": str(out / "public_edge_canary.json"),
        "canary_prom": str(out / "public_edge_canary.prom"),
        "route_json": str(out / "public_edge_route.json"),
    }
    _write_atomic(Path(files["canary_json"]), json.dumps(state, indent=2, sort_keys=True) + "\n")
    _write_atomic(Path(files["canary_prom"]), render_metrics(state))
    route = {
        "schema": 1,
        "node": state.get("node"),
        "ts": state.get("ts"),
        "ok": state.get("ok"),
        "preferred_target": state.get("preferred_target"),
        "preferred_url": state.get("preferred_url"),
        "reason": state.get("reason"),
    }
    _write_atomic(Path(files["route_json"]), json.dumps(route, indent=2, sort_keys=True) + "\n")
    return files


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--node", default=socket.gethostname())
    ap.add_argument("--target", action="append", default=[],
                    help="NAME=URL probe target (repeatable; first is primary)")
    ap.add_argument("--fallback-url", action="append", default=[],
                    help="convenience fallback URL (target fallback, fallback2, ...)")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    ap.add_argument("--output-dir", default=None)
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    specs = list(args.target)
    if not specs and not args.fallback_url:
        specs = [f"direct={DEFAULT_URL}"]
    for idx, url in enumerate(args.fallback_url):
        name = "fallback" if idx == 0 else f"fallback{idx + 1}"
        specs.append(f"{name}={url}")
    targets = parse_targets(specs)
    if not targets:
        print("FAIL: no probe targets configured", file=sys.stderr)
        return 2

    state = evaluate(args.node, targets, timeout=args.timeout)
    out_dir = args.output_dir or os.environ.get(
        "HERMES_BOT_DIR", os.path.expanduser("~/.hermes/bot")
    )
    if not args.no_write:
        write_outputs(state, out_dir)
    if args.json:
        print(json.dumps(state, indent=2, sort_keys=True))
    else:
        for name, res in state["targets"].items():
            print(
                f"{args.node} {name}: ok={res['ok']} dns={res['dns_ok']} "
                f"tcp={res['tcp_ok']} tls={res['tls_ok']} http={res['http_code']} "
                f"latency_ms={res['latency_ms']} error={res['error'] or '-'}"
            )
        print(f"preferred={state['preferred_target'] or '-'} url={state['preferred_url'] or '-'} "
              f"reason={state['reason']}")
    return 0 if state["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
