#!/usr/bin/env python3
"""opencode_session_reaper.py — report/clean stale unattached OpenCode sessions.

Session managers (tmux/screen) keep OpenCode alive across SSH disconnects. A
forgotten unattached session can consume RAM/CPU indefinitely. This tool
reports sessions named `oc-*` or `oc-serve-*` that are unattached and older
than the TTL. Dry-run is the default; `--apply` kills only those stale manager
sessions. It never deletes opencode.db rows or session history.

Usage:
  opencode_session_reaper.py [--ttl-hours 24] [--json] [--apply] [--output PATH]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SESSION_PREFIXES = ("oc-", "oc-serve-")
TMUX_RE = re.compile(r"^([^\s]+)\s+(\d+)\s+(\d+)")
SCREEN_RE = re.compile(r"^\s*(\d+)\.([^\s]+)\s+\(([^)]*)\)")
PS_RE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(.*)$")


def parse_tmux(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        m = TMUX_RE.match(line.strip())
        if not m:
            continue
        name, created, attached = m.group(1), int(m.group(2)), int(m.group(3))
        out.append({"kind": "tmux", "name": name, "created": created, "attached": attached > 0})
    return out


def parse_screen(text: str) -> list[dict]:
    out = []
    for line in (text or "").splitlines():
        m = SCREEN_RE.match(line)
        if not m:
            continue
        pid, name, state = int(m.group(1)), m.group(2), m.group(3)
        # screen -ls shows Detached / Attached / (Dead ???)
        out.append(
            {
                "kind": "screen",
                "name": name,
                "pid": pid,
                "attached": state.lower().startswith("attached") and "detached" not in state.lower(),
            }
        )
    return out


def parse_ps(text: str, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    out = []
    for line in (text or "").splitlines():
        m = PS_RE.match(line)
        if not m:
            continue
        pid, etimes, args = int(m.group(1)), int(m.group(2)), m.group(3)
        if "opencode" not in args or " serve" not in args + " ":
            continue
        out.append(
            {
                "kind": "process",
                "pid": pid,
                "age_s": etimes,
                "started": now - etimes,
                "args": args,
            }
        )
    return out


def evaluate(
    tmux_sessions: list[dict],
    screen_sessions: list[dict],
    processes: list[dict],
    *,
    now: float | None = None,
    ttl_s: float = 86400.0,
) -> dict:
    now = time.time() if now is None else now
    stale: list[dict] = []
    active: list[dict] = []
    for sess in list(tmux_sessions) + list(screen_sessions):
        name = str(sess.get("name") or "")
        if not name.startswith(SESSION_PREFIXES):
            continue
        attached = bool(sess.get("attached"))
        if sess.get("kind") == "tmux":
            created = float(sess.get("created") or 0)
            age = max(0.0, now - created) if created else 0.0
        else:
            age = float(sess.get("age_s") or 0.0)
        item = {
            "kind": sess.get("kind"),
            "name": name,
            "pid": sess.get("pid"),
            "attached": attached,
            "age_s": round(age, 1),
        }
        if attached:
            item["reason"] = "attached"
            active.append(item)
        elif age >= ttl_s:
            item["reason"] = "unattached_older_than_ttl"
            stale.append(item)
        else:
            item["reason"] = "unattached_within_ttl"
            active.append(item)
    for proc in processes:
        age = float(proc.get("age_s") or 0.0)
        item = {
            "kind": "process",
            "name": "opencode-serve",
            "pid": proc.get("pid"),
            "attached": False,
            "age_s": round(age, 1),
            "args": proc.get("args"),
        }
        if age >= ttl_s:
            item["reason"] = "orphan_process_older_than_ttl"
            stale.append(item)
        else:
            item["reason"] = "process_within_ttl"
            active.append(item)
    return {
        "ts": int(now),
        "ttl_s": ttl_s,
        "stale": stale,
        "active": active,
        "stale_count": len(stale),
    }


def _run(cmd: list[str], timeout: int = 10) -> str:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def collect_live() -> dict:
    tmux_out = _run(
        ["tmux", "list-sessions", "-F", "#{session_name} #{session_created} #{session_attached}"]
    )
    screen_out = _run(["screen", "-ls"])
    ps_out = _run(["ps", "-eo", "pid,etimes,args"])
    return {
        "tmux": parse_tmux(tmux_out),
        "screen": parse_screen(screen_out),
        "processes": parse_ps(ps_out),
    }


def apply_stale(report: dict) -> list[dict]:
    actions = []
    for item in report.get("stale") or []:
        if item["kind"] == "tmux":
            cmd = ["tmux", "kill-session", "-t", item["name"]]
        elif item["kind"] == "screen":
            cmd = ["screen", "-S", item["name"], "-X", "quit"]
        else:
            # Orphan processes are reported only; do not kill blindly.
            actions.append({"item": item, "action": "report_only"})
            continue
        proc = subprocess.run(cmd, capture_output=True, text=True)
        actions.append({"item": item, "command": cmd, "returncode": proc.returncode})
    return actions


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ttl-hours", type=float, default=24.0)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--output", default=None)
    args = ap.parse_args(argv)
    live = collect_live()
    report = evaluate(
        live["tmux"], live["screen"], live["processes"],
        ttl_s=args.ttl_hours * 3600.0,
    )
    report["applied"] = False
    if args.apply:
        report["actions"] = apply_stale(report)
        report["applied"] = True
    if args.output:
        out = Path(args.output).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(out.suffix + ".tmp")
        tmp.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, out)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"stale={report['stale_count']} active={len(report['active'])} "
            f"ttl_hours={args.ttl_hours:g} applied={report['applied']}"
        )
        for item in report["stale"]:
            print(f"  stale {item['kind']} {item['name']} pid={item.get('pid')} "
                  f"age_s={item['age_s']} reason={item['reason']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
