#!/usr/bin/env python3
"""coordinator_backup.py — snapshot the coordinator DB and push replicas.

The coordinator state is a small SQLite DB. Every run:
  1. consistent `sqlite3 .backup` snapshot under ~/.hermes/bot/backups/
  2. prune to the configured keep count
  3. scp the snapshot to each standby as coordinator_replica.db

This is the first HA layer (coordinator state). Gateway/board replication is
separate and remains a follow-up.

Usage:
  coordinator_backup.py --once [--json] [--no-remote]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
DB = BOT / "fleet_coordinator.db"
CONFIG = BOT / "coordinator_backup.yaml"
DEFAULTS = {
    "dir": str(BOT / "backups"),
    "keep": 12,
    "replicas": ["node-c", "node-g"],
    "remote_path": "~/.hermes/bot/coordinator_replica.db",
}
LOG = BOT / "coordinator_backup_log.jsonl"


def load_config(path: Path | None = None) -> dict:
    cfg = dict(DEFAULTS)
    try:
        import yaml
        data = yaml.safe_load(Path(path or CONFIG).read_text()) or {}
        if isinstance(data, dict):
            cfg.update(data)
    except Exception:
        pass
    return cfg


def snapshot(db: Path | None = None, outdir: Path | None = None,
             keep: int = 12) -> Path | None:
    src = Path(db or DB)
    if not src.exists():
        return None
    d = Path(outdir or DEFAULTS["dir"]).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"fleet_coordinator-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.db"
    try:
        con = sqlite3.connect(str(src), timeout=20)
        dst = sqlite3.connect(str(dest))
        con.backup(dst)
        dst.close()
        con.close()
    except Exception:
        try:
            dest.unlink()
        except OSError:
            pass
        return None
    backups = sorted(d.glob("fleet_coordinator-*.db"),
                     key=lambda p: p.stat().st_mtime)
    others = [b for b in backups if b != dest]
    excess = len(others) - max(0, int(keep) - 1)
    for old in others[:max(0, excess)]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


def replicate(snapshot_path: Path, cfg: dict, *,
              run=None) -> list[dict]:
    out = []
    runner = run or subprocess.run
    for host in cfg.get("replicas") or []:
        target = f"{host}:{cfg.get('remote_path')}"
        try:
            proc = runner(["scp", "-q", str(snapshot_path), target],
                          capture_output=True, text=True, timeout=60)
            ok = getattr(proc, "returncode", 1) == 0
            out.append({"host": host, "ok": ok,
                        "error": None if ok else (proc.stderr or "")[:200]})
        except Exception as exc:  # noqa: BLE001
            out.append({"host": host, "ok": False, "error": str(exc)[:200]})
    return out


def run_once(cfg: dict | None = None, *, remote: bool = True,
             run=None, db: Path | None = None) -> dict:
    cfg = cfg or load_config()
    snap = snapshot(db, Path(cfg.get("dir") or DEFAULTS["dir"]),
                    int(cfg.get("keep") or 12))
    rec = {"ts": time.time(), "snapshot": str(snap) if snap else None,
           "replicas": []}
    if snap and remote:
        rec["replicas"] = replicate(snap, cfg, run=run)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except Exception:
        pass
    return rec


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Coordinator DB snapshot + replicas")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--no-remote", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    rec = run_once(remote=not args.no_remote)
    print(json.dumps(rec, indent=1) if args.json else
          f"snapshot={rec['snapshot']} replicas={rec['replicas']}")
    return 0 if rec["snapshot"] else 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
