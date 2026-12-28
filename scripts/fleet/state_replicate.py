#!/usr/bin/env python3
"""state_replicate.py — atomic snapshot + manifest for Kalman history (WS2A).

The router's price/burn predictions depend on two things that must survive a
proxy switch:

  1. the append-only history in ``zai_usage.db`` (``api_calls`` +
     ``kalman_samples``), and
  2. the small in-memory filter snapshot in ``kalman_state.json``.

This tool makes a consistent SQLite backup of the history DB, copies the state
snapshot/tuning file, and writes a manifest with checksums, row counts,
``max(ts)`` watermarks and the lease epoch. ``--check`` proves the latest
snapshot is fresh enough to promote a standby. ``--remote`` pushes the snapshot
over SSH (the caller supplies the warm-standby target).

It never writes to the live DB or touches the running proxy.

Usage:
  state_replicate.py --once [--retain 12] [--json]
  state_replicate.py --check [--max-lag-s 120] [--json]
  state_replicate.py --once --remote fleet@standby:/home/fleet/.hermes/bot/state-snapshots
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_DB = Path.home() / ".hermes" / "bot" / "zai_usage.db"
DEFAULT_STATE = Path.home() / ".hermes" / "bot" / "kalman_state.json"
DEFAULT_TUNING = Path.home() / ".hermes" / "bot" / "kalman_tuning.json"
DEFAULT_OUT = Path.home() / ".hermes" / "bot" / "state-snapshots"
DEFAULT_CONFIG = Path.home() / ".hermes" / "bot" / "kalman_state.yaml"


def load_config(path: str | os.PathLike | None = None) -> dict:
    p = Path(path or DEFAULT_CONFIG).expanduser()
    if not p.exists():
        return {}
    try:
        import yaml  # type: ignore
        data = yaml.safe_load(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    out: dict = {}
    for line in p.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, val = line.split(":", 1)
        val = val.strip().strip('"').strip("'")
        if val.lower() in ("true", "false"):
            out[key.strip()] = val.lower() == "true"
        elif val.isdigit():
            out[key.strip()] = int(val)
        else:
            out[key.strip()] = val
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _table_stats(conn: sqlite3.Connection, table: str) -> tuple[int, float | None]:
    try:
        row = conn.execute(
            f"SELECT COUNT(*), MAX(ts) FROM {table}").fetchone()
        return int(row[0] or 0), (float(row[1]) if row[1] is not None else None)
    except Exception:
        return 0, None


def db_stats(db: Path) -> dict:
    if not db.exists():
        return {"path": str(db), "exists": False}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            calls_n, calls_ts = _table_stats(conn, "api_calls")
            samples_n, samples_ts = _table_stats(conn, "kalman_samples")
        finally:
            conn.close()
        return {
            "path": str(db), "exists": True,
            "api_calls_count": calls_n, "api_calls_max_ts": calls_ts,
            "kalman_samples_count": samples_n, "kalman_samples_max_ts": samples_ts,
        }
    except Exception as exc:  # noqa: BLE001
        return {"path": str(db), "exists": True, "error": str(exc)}


def _backup_db(src: Path, dst: Path) -> None:
    src_con = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    dst_con = sqlite3.connect(dst)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()


def snapshot(db: Path = DEFAULT_DB, state: Path = DEFAULT_STATE,
             tuning: Path = DEFAULT_TUNING, out_dir: Path = DEFAULT_OUT,
             retain: int = 12, epoch: int = 0, dry_run: bool = False) -> dict:
    """Create one atomic snapshot directory + manifest."""
    stats = db_stats(db)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    dest = Path(out_dir).expanduser() / stamp
    manifest = {
        "version": 1,
        "ts": int(time.time()),
        "stamp": stamp,
        "leader_epoch": int(epoch),
        "source_db": str(db),
        "db": stats,
        "files": {},
    }
    if dry_run:
        manifest["dry_run"] = True
        return manifest
    dest.mkdir(parents=True, exist_ok=True)
    if db.exists():
        snap_db = dest / "zai_usage.db"
        _backup_db(db, snap_db)
        manifest["files"]["zai_usage.db"] = {
            "sha256": _sha256(snap_db), "bytes": snap_db.stat().st_size}
    for name, p in (("kalman_state.json", state), ("kalman_tuning.json", tuning)):
        p = Path(p).expanduser()
        if p.exists():
            target = dest / name
            shutil.copy2(p, target)
            manifest["files"][name] = {
                "sha256": _sha256(target), "bytes": target.stat().st_size}
    manifest["ok"] = bool(manifest["files"])
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=1))
    _prune(Path(out_dir).expanduser(), retain)
    return manifest


def _prune(out_dir: Path, retain: int) -> None:
    if retain <= 0:
        return
    dirs = sorted([p for p in out_dir.iterdir() if p.is_dir()],
                  key=lambda p: p.name)
    for old in dirs[:-retain]:
        shutil.rmtree(old, ignore_errors=True)


def latest(out_dir: Path = DEFAULT_OUT) -> dict | None:
    root = Path(out_dir).expanduser()
    if not root.exists():
        return None
    for d in sorted([p for p in root.iterdir() if p.is_dir()], reverse=True):
        m = d / "manifest.json"
        try:
            data = json.loads(m.read_text())
            data["_dir"] = str(d)
            return data
        except Exception:
            continue
    return None


def check(db: Path = DEFAULT_DB, out_dir: Path = DEFAULT_OUT,
          max_lag_s: float = 120.0) -> dict:
    """Return {ok, reason, manifest, current} for the latest snapshot."""
    m = latest(out_dir)
    if m is None:
        return {"ok": False, "reason": "no snapshot", "manifest": None,
                "current": db_stats(db)}
    current = db_stats(db)
    problems = []
    age = time.time() - float(m.get("ts") or 0)
    if age > max_lag_s:
        problems.append(f"snapshot age {age:.0f}s > {max_lag_s:.0f}s")
    for table, count_key, ts_key in (
            ("api_calls", "api_calls_count", "api_calls_max_ts"),
            ("kalman_samples", "kalman_samples_count", "kalman_samples_max_ts")):
        snap_count = int((m.get("db") or {}).get(count_key) or 0)
        cur_count = int(current.get(count_key) or 0)
        if cur_count < snap_count:
            problems.append(f"{table} count {cur_count} < snapshot {snap_count}")
        snap_ts = (m.get("db") or {}).get(ts_key)
        cur_ts = current.get(ts_key)
        if snap_ts is not None and cur_ts is not None:
            lag = float(cur_ts) - float(snap_ts)
            if lag > max_lag_s:
                problems.append(f"{table} watermark lag {lag:.0f}s > {max_lag_s:.0f}s")
    return {"ok": not problems, "reason": "; ".join(problems) or "warm",
            "manifest": m, "current": current, "age_s": round(age, 1)}


def push_remote(snapshot_dir: Path, remote: str, ssh_key: str | None = None,
                timeout: int = 90) -> bool:
    """Copy a snapshot directory to ``user@host:path`` with scp."""
    if not remote:
        return True
    cmd = ["scp", "-r", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes"]
    if ssh_key:
        cmd += ["-i", os.path.expanduser(ssh_key)]
    cmd += [str(snapshot_dir), remote]
    try:
        return subprocess.run(cmd, timeout=timeout).returncode == 0
    except Exception:
        return False


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Kalman history/state replication (WS2A)")
    ap.add_argument("--once", action="store_true", help="take one snapshot (default)")
    ap.add_argument("--check", action="store_true", help="verify the latest snapshot")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--state", default=str(DEFAULT_STATE))
    ap.add_argument("--tuning", default=str(DEFAULT_TUNING))
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--retain", type=int, default=None)
    ap.add_argument("--epoch", type=int,
                    default=int(os.environ.get("HERMES_LEADER_EPOCH", "0")))
    ap.add_argument("--max-lag-s", type=float, default=None)
    ap.add_argument("--remote", default=None)
    ap.add_argument("--ssh-key", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config()
    out_dir = Path(args.out_dir or cfg.get("out_dir") or DEFAULT_OUT).expanduser()
    retain = int(args.retain if args.retain is not None
                 else cfg.get("retain", 12))
    max_lag = float(args.max_lag_s if args.max_lag_s is not None
                    else cfg.get("max_lag_s", 120.0))
    remote = args.remote if args.remote is not None else str(cfg.get("remote") or "")
    ssh_key = args.ssh_key if args.ssh_key is not None else str(cfg.get("ssh_key") or "")

    if args.check:
        result = check(Path(args.db).expanduser(), out_dir, max_lag)
        print(json.dumps(result, indent=1) if args.json else result["reason"])
        return 0 if result["ok"] else 1

    manifest = snapshot(Path(args.db).expanduser(), Path(args.state).expanduser(),
                        Path(args.tuning).expanduser(), out_dir,
                        retain=retain, epoch=args.epoch, dry_run=args.dry_run)
    pushed = True
    if remote and not args.dry_run:
        dest = out_dir / manifest["stamp"]
        pushed = push_remote(dest, remote, ssh_key or None)
        manifest["remote"] = remote
        manifest["remote_ok"] = pushed
    print(json.dumps(manifest, indent=1) if args.json
          else f"snapshot={manifest['stamp']} files={list(manifest['files'])} "
               f"remote={'ok' if pushed else 'FAILED'}")
    return 0 if manifest.get("ok") and pushed else 1


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
