#!/usr/bin/env python3
"""bandwidth_meter.py — meter the metered local gateway and attribute usage.

The home gateway cap is 350 GB/month (resets on the 1st). This samples, per
host, the bytes moved by:
  * each physical egress interface (``/proc/net/dev`` deltas),
  * selected systemd services (``IPAccounting=yes`` -> IPIngress/EgressBytes),
  * each Docker container (``docker stats`` cumulative NetIO deltas),
and appends deltas to ``~/.hermes/state/bandwidth.db``. ``--report`` rolls the
current cycle up by scope/name; ``--guard`` returns ok/warn/pause for the
budget guard. Process-level attribution (bpftrace/nethogs) is a follow-up.

Usage:
  bandwidth_meter.py --once            # sample + record (timer)
  bandwidth_meter.py --report [--json] # current-cycle rollup
  bandwidth_meter.py --guard [--json]  # budget guard decision
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CONFIG = {
    "budget_gb": 350,
    "cycle_day": 1,
    "warn_pct": 70,
    "pause_pct": 80,
    "services": [
        "operator@example.com",
        "operator@example.com",
        "hermes-gateway.service",
        "zai-proxy.service",
    ],
    "exclude_iface_prefixes": [
        "lo", "docker", "br-", "veth", "virbr", "loomtap", "vnet",
        "fips", "tun-", "wt0", "p2p-", "wwp", "tap",
    ],
    # Metered-path scoping: when non-empty, only these physical ifaces are
    # counted toward the budget (the metered home gateway is reached via
    # enp0s31f6 + wlp58s0; other uplinks are not metered).
    "include_interfaces": [],
    # Interfaces the heavy-job detector watches (defaults to include_interfaces).
    "metered_interfaces": [],
    # Overlay ifaces metered separately under scope "overlay" as a fleet-leak
    # signal (NetBird → wt0). Not counted toward the physical budget.
    "overlay_interfaces": ["wt0"],
    # Heavy-job detection: alert when (rx+tx) on a metered iface exceeds
    # `heavy_sample_mb` in `heavy_strikes` consecutive 1-minute samples.
    "heavy_sample_mb": 250,
    "heavy_strikes": 2,
    "alert_cmd": "",
    "alert_cooldown_s": 3600,
    # Alert if a day's overlay total exceeds this (fleet using NetBird again).
    "overlay_daily_warn_gb": 1.0,
}

SAMPLE_SQL = """
CREATE TABLE IF NOT EXISTS samples (
  ts REAL, host TEXT, scope TEXT, name TEXT, rx INTEGER, tx INTEGER
);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS counters (
  scope TEXT, name TEXT, ts REAL, rx INTEGER, tx INTEGER,
  PRIMARY KEY (scope, name)
);
"""


def default_paths() -> tuple[Path, Path]:
    home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    return (home / "bot" / "bandwidth.json",
            home / "state" / "bandwidth.db")


# ---------------------------------------------------------------- pure logic
def parse_proc_net_dev(text: str) -> dict[str, tuple[int, int]]:
    """Parse ``/proc/net/dev`` -> ``{iface: (rx_bytes, tx_bytes)}``."""
    out: dict[str, tuple[int, int]] = {}
    for line in text.splitlines()[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        fields = rest.split()
        if len(fields) < 9:
            continue
        out[iface.strip()] = (int(fields[0]), int(fields[8]))
    return out


def is_physical_iface(name: str, exclude_prefixes: list[str],
                      sysfs_root: str = "/sys/class/net") -> bool:
    """True for real NICs (excludes virtual/overlay/wwan/docker interfaces)."""
    if any(name.startswith(p) for p in exclude_prefixes):
        return False
    if name == "lo":
        return False
    # A physical NIC has a sysfs ``device`` symlink; virtual ones do not.
    device = Path(sysfs_root) / name / "device"
    if Path(sysfs_root).is_dir() and not device.exists():
        return False
    return True


def cycle_start_ts(now: float, cycle_day: int) -> float:
    """Epoch of the most recent ``cycle_day`` (1-based) at 00:00 local time."""
    dt = datetime.fromtimestamp(now)
    day = max(1, min(28, int(cycle_day)))
    year, month = dt.year, dt.month
    if dt.day < day:
        month -= 1
        if month == 0:
            month, year = 12, year - 1
    return datetime(year, month, day).timestamp()


def guard_level(total_bytes: float, budget_gb: float,
                warn_pct: float, pause_pct: float) -> str:
    if budget_gb <= 0:
        return "ok"
    used_pct = (total_bytes / (budget_gb * 1024 ** 3)) * 100
    if used_pct >= pause_pct:
        return "pause"
    if used_pct >= warn_pct:
        return "warn"
    return "ok"


def format_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


def delta(prev: tuple[int, int] | None, cur: tuple[int, int]) -> tuple[int, int]:
    """Non-negative (rx,tx) delta; resets/wraps yield 0 rather than huge values."""
    if prev is None:
        return (0, 0)
    return (max(0, cur[0] - prev[0]), max(0, cur[1] - prev[1]))


def _iface_allowed(name: str, cfg: dict) -> bool:
    """Respect the metered-path allowlist (empty list = all physical ifaces)."""
    inc = cfg.get("include_interfaces") or []
    return (not inc) or (name in inc)


def _ss_bin() -> str | None:
    for cand in ("/usr/sbin/ss", "/bin/ss", "/usr/bin/ss"):
        if os.path.exists(cand):
            return cand
    return shutil.which("ss")


def top_processes(limit: int = 3) -> list[tuple[str, int]]:
    """Best-effort per-process socket byte totals (own sockets only)."""
    ss = _ss_bin()
    if not ss:
        return []
    try:
        out = subprocess.run([ss, "-tinp", "state", "established"],
                             capture_output=True, text=True, timeout=8).stdout
    except Exception:
        return []
    totals: dict[str, int] = {}
    cur: str | None = None
    for line in out.splitlines():
        proc = re.search(r'users:\(\("([^"]+)"', line)
        if proc:
            cur = proc.group(1)
        br = re.search(r"bytes_received:(\d+)", line)
        ba = re.search(r"bytes_acked:(\d+)", line)
        if cur and (br or ba):
            add = 0
            if br:
                add += int(br.group(1))
            if ba:
                add += int(ba.group(1))
            totals[cur] = totals.get(cur, 0) + add
    return sorted(totals.items(), key=lambda kv: kv[1], reverse=True)[:limit]


def _state_dir() -> Path:
    return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))) / "state"


def _load_guard_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def _save_guard_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state))
    except OSError:
        pass


def emit_alert(cfg: dict, text: str) -> None:
    """Log an alert and (best-effort) invoke the configured alert_cmd."""
    home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
    log = home / "logs" / "bandwidth-alerts.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a") as fh:
            fh.write(f"[{datetime.now(timezone.utc).isoformat()}] {text}\n")
    except OSError:
        pass
    cmd = (cfg.get("alert_cmd") or "").strip()
    if cmd:
        try:
            subprocess.run(shlex.split(cmd) + [text],
                           capture_output=True, timeout=30)
        except Exception:
            pass


def overlay_day_total(db_path: Path, now: float | None = None) -> int:
    """Bytes on overlay ifaces for the current local day."""
    now = now or time.time()
    start = datetime.fromtimestamp(now).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(rx+tx),0) FROM samples "
            "WHERE scope='overlay' AND ts>=?", (start,)).fetchone()
    finally:
        conn.close()
    return int(row[0] or 0)


def _guardian(cfg: dict, db_path: Path, host: str,
              written: list[tuple]) -> None:
    """Detect sustained heavy samples and overlay leakage; alert immediately."""
    state_path = _state_dir() / "bandwidth_guard.json"
    state = _load_guard_state(state_path)
    strikes = state.setdefault("strikes", {})
    last_alert = state.setdefault("last_alert", {})
    now = time.time()
    cooldown = int(cfg.get("alert_cooldown_s", 3600))
    metered = cfg.get("metered_interfaces") or cfg.get("include_interfaces") or []
    heavy_mb = float(cfg.get("heavy_sample_mb", 250))
    need_strikes = int(cfg.get("heavy_strikes", 2))

    for scope, name, rx, tx in written:
        if scope != "iface":
            continue
        if metered and name not in metered:
            continue
        mb = (rx + tx) / 1048576.0
        if mb >= heavy_mb:
            strikes[name] = strikes.get(name, 0) + 1
        else:
            strikes[name] = 0
        if strikes.get(name, 0) >= need_strikes and \
                now - float(last_alert.get(name, 0)) >= cooldown:
            gb_h = mb * 60.0 / 1024.0
            tops = top_processes()
            top_txt = ", ".join(f"{p}={b / 1e6:.1f}MB" for p, b in tops) or "n/a"
            emit_alert(cfg,
                       f"⚠️ bandwidth: {host} {name} heavy — {mb:.0f} MB/min "
                       f"(~{gb_h:.1f} GB/h). top: {top_txt}")
            last_alert[name] = now
            strikes[name] = 0

    # Overlay (NetBird) leakage: alert once per day when over the warn line.
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    if float(cfg.get("overlay_daily_warn_gb", 1.0)) > 0:
        tot = overlay_day_total(db_path, now)
        if tot >= float(cfg["overlay_daily_warn_gb"]) * 1024 ** 3 and \
                last_alert.get("overlay_day") != day:
            emit_alert(cfg,
                       f"⚠️ bandwidth: {host} overlay (wt0) {format_bytes(tot)} "
                       f"so far on {day} — fleet may be using NetBird again")
            last_alert["overlay_day"] = day

    _save_guard_state(state_path, state)


def parse_docker_netio(text: str) -> dict[str, tuple[int, int]]:
    """Parse ``docker stats --no-stream --format '{{.Name}} {{.NetIO}}'``."""
    out: dict[str, tuple[int, int]] = {}
    for line in text.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2 or "/" not in parts[1]:
            continue
        name = parts[0]
        rx_s, tx_s = (x.strip() for x in parts[1].split("/", 1))
        out[name] = (_parse_size(rx_s), _parse_size(tx_s))
    return out


_SIZE_RE = re.compile(r"([0-9.]+)\s*([kKmMgGtT]?)[bB]")


def _parse_size(text: str) -> int:
    m = _SIZE_RE.match(text.strip())
    if not m:
        return 0
    val = float(m.group(1))
    mult = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}
    return int(val * mult.get(m.group(2).lower(), 1))


# ---------------------------------------------------------------- db + io
def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.executescript(SAMPLE_SQL)
    return conn


def _load_config(path: Path) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(path.read_text()))
    except Exception:
        pass
    return cfg


def _prev(conn, scope: str, name: str) -> tuple[int, int] | None:
    row = conn.execute(
        "SELECT rx, tx FROM counters WHERE scope=? AND name=?",
        (scope, name)).fetchone()
    return (row[0], row[1]) if row else None


def _record(conn, ts: float, host: str, scope: str, name: str,
            cur: tuple[int, int]) -> tuple[int, int]:
    d = delta(_prev(conn, scope, name), cur)
    if d != (0, 0):
        conn.execute("INSERT INTO samples VALUES (?,?,?,?,?,?)",
                     (ts, host, scope, name, d[0], d[1]))
    conn.execute(
        "INSERT OR REPLACE INTO counters VALUES (?,?,?,?,?)",
        (scope, name, ts, cur[0], cur[1]))
    return d


def _service_bytes(unit: str) -> tuple[int, int] | None:
    try:
        out = subprocess.run(
            ["systemctl", "show", unit, "-p", "IPIngressBytes", "-p", "IPEgressBytes"],
            capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    vals = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            vals[k] = v
    if "IPIngressBytes" not in vals:
        return None  # IPAccounting not enabled (or numeric overflow)
    try:
        return (int(vals["IPIngressBytes"]), int(vals["IPEgressBytes"]))
    except ValueError:
        return None


def sample_once(cfg: dict, db_path: Path, host: str) -> list[tuple]:
    ts = time.time()
    conn = _connect(db_path)
    written: list[tuple] = []
    try:
        with open("/proc/net/dev") as fh:
            ifaces = parse_proc_net_dev(fh.read())
        for name, cur in ifaces.items():
            if name in (cfg.get("overlay_interfaces") or []):
                d = _record(conn, ts, host, "overlay", name, cur)
                if d != (0, 0):
                    written.append(("overlay", name, *d))
                continue
            if not is_physical_iface(name, cfg["exclude_iface_prefixes"]):
                continue
            if not _iface_allowed(name, cfg):
                continue
            d = _record(conn, ts, host, "iface", name, cur)
            if d != (0, 0):
                written.append(("iface", name, *d))

        for unit in cfg.get("services", []):
            cur = _service_bytes(unit)
            if cur is None:
                continue
            d = _record(conn, ts, host, "service", unit, cur)
            if d != (0, 0):
                written.append(("service", unit, *d))

        try:
            out = subprocess.run(
                ["docker", "stats", "--no-stream",
                 "--format", "{{.Name}} {{.NetIO}}"],
                capture_output=True, text=True, timeout=20).stdout
            for name, cur in parse_docker_netio(out).items():
                d = _record(conn, ts, host, "container", name, cur)
                if d != (0, 0):
                    written.append(("container", name, *d))
        except Exception:
            pass

        conn.commit()
    finally:
        conn.close()
    try:
        _guardian(cfg, db_path, host, written)
    except Exception:
        pass
    return written


def report(db_path: Path, cycle_day: int, now: float | None = None) -> dict:
    now = now or time.time()
    start = cycle_start_ts(now, cycle_day)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT scope, name, SUM(rx), SUM(tx) FROM samples WHERE ts>=? "
            "GROUP BY scope, name ORDER BY SUM(rx)+SUM(tx) DESC", (start,)).fetchall()
    finally:
        conn.close()
    total = sum(r[2] + r[3] for r in rows)
    return {"cycle_start": start, "total_bytes": total,
            "rows": [{"scope": r[0], "name": r[1], "rx": r[2], "tx": r[3]} for r in rows],
            "daily": daily_breakdown(db_path, now=now)}


def daily_breakdown(db_path: Path, days: int = 7, now: float | None = None) -> list[dict]:
    """Per-day physical-interface totals (bytes) for the last `days` — the
    anomaly view that a single cycle total hides (Phase V0.2)."""
    now = now or time.time()
    since = now - days * 86400
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT ts, rx, tx FROM samples WHERE scope='iface' AND ts>=?",
            (since,)).fetchall()
    finally:
        conn.close()
    by: dict[str, int] = {}
    for ts, rx, tx in rows:
        day = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        by[day] = by.get(day, 0) + (rx or 0) + (tx or 0)
    return [{"day": d, "bytes": by[d]} for d in sorted(by)]


def main(argv: list[str]) -> int:
    cfg_path, db_path = default_paths()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--config", default=str(cfg_path))
    ap.add_argument("--db", default=str(db_path))
    ap.add_argument("--host", default=os.uname().nodename)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--guard", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    cfg = _load_config(Path(args.config))
    db = Path(args.db)

    if args.once:
        written = sample_once(cfg, db, args.host)
        print(f"recorded {len(written)} deltas -> {db}")
        return 0

    rep = report(db, cfg.get("cycle_day", 1))
    level = guard_level(rep["total_bytes"], cfg.get("budget_gb", 350),
                        cfg.get("warn_pct", 70), cfg.get("pause_pct", 80))
    if args.guard:
        payload = {"level": level, "total_bytes": rep["total_bytes"],
                   "total": format_bytes(rep["total_bytes"]),
                   "budget_gb": cfg.get("budget_gb")}
        print(json.dumps(payload) if args.json else f"guard: {level} "
              f"({payload['total']} used)")
        return {"ok": 0, "warn": 0, "pause": 2}[level]

    if args.json:
        print(json.dumps({**rep, "level": level,
                          "cycle_start_iso": datetime.fromtimestamp(
                              rep["cycle_start"], timezone.utc).isoformat()}))
    else:
        print(f"cycle since {datetime.fromtimestamp(rep['cycle_start']).isoformat()} "
              f"— total {format_bytes(rep['total_bytes'])} (guard: {level})")
        for r in rep["rows"][:20]:
            print(f"  {r['scope']:10} {r['name']:34} "
                  f"rx {format_bytes(r['rx'])} tx {format_bytes(r['tx'])}")
        for d in rep.get("daily", [])[-7:]:
            print(f"  day {d['day']} {format_bytes(d['bytes'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
