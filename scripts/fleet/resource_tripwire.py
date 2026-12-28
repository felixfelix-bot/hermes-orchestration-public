#!/usr/bin/env python3
"""resource_tripwire.py — detect the resource-exhaustion preconditions that
caused the 2026-09-30 and 2026-10-06 incidents, before they take a node down.

Checks (all local, pure stdlib, never raises):
  * disk used% / free on the Hermes filesystem
  * inode used% (the 2026-10-06 node-g failure: 100% inodes with disk at 69%)
  * load1 per CPU and swap use
  * ~/.hermes/bot/fleet_lkg snapshot count (the LKG leak: 474 on 09-30,
    12,383 on node-g by 10-06)
  * ~/.hermes/hermes-kanban loose-object count (4.44M on node-g)
  * state.db health: SQLite header + journal_mode + stale sidecars
  * stale git maintenance locks in the kanban repo (gc.pid / rebase-merge)
  * bulk serialization lock held too long (`hermes-bulk.lock`; 2026-10-06:
    a Type=simple daemon held it ~26h and silently skipped every bulk job)
  * `bulk-serial.sh` wrapping a long-running unit (the root cause above)

Writes ~/.hermes/bot/resource_tripwire.json and (with --strict) exits 2 when any
CRITICAL finding is present, 1 when only warnings, else 0. Intended to run from
a timer and from `fleet_health`.

Usage:
  resource_tripwire.py            # compute + write json
  resource_tripwire.py --json     # print findings
  resource_tripwire.py --strict   # non-zero exit on warn/critical
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
OUT = HERMES / "bot" / "resource_tripwire.json"
FLEET_LKG = HERMES / "bot" / "fleet_lkg"
KANBAN_REPO = Path(os.environ.get("KANBAN_REPO", os.path.expanduser("~/hermes-kanban")))
STATE_DB = HERMES / "profiles" / "manager" / "state.db"
BULK_LOCK_NAME = "hermes-bulk.lock"
# On-threshold action (2026-10-06): the tripwire used to only warn about kanban
# loose objects; now it also triggers a bounded gc above this count so the repo
# can never grow until it exhausts the filesystem inodes again (node-e filled a
# 9.83M-inode ext4). Set RESOURCE_TRIPWIRE_GC=0 to revert to report-only.
KANBAN_GC_THRESHOLD = int(os.environ.get("KANBAN_GC_THRESHOLD", "200000"))
KANBAN_GC_SCRIPT = Path(os.environ.get(
    "KANBAN_GC_SCRIPT", os.path.expanduser("~/.hermes/scripts/kanban_gc.sh")))

# (warn, critical). Percentages are 0..100.
THRESHOLDS = {
    # disk warn lowered 90 -> 85 (2026-10-07): / reached 96% before the operator
    # acted and the gateway failed its own writes. Warn with headroom to spare.
    "disk_used_pct": (85.0, 95.0),
    "inode_used_pct": (85.0, 95.0),
    "d_state_count": (5.0, 20.0),
    "load_per_cpu": (1.5, 3.0),
    "swap_used_pct": (50.0, 80.0),
    # PSI "some avg10" (%) — 2026-10-08 memory/IO stall that masqueraded as
    # provider failures (503s, 3600s timeouts, append SystemError).
    "psi_mem_avg10": (10.0, 25.0),
    "psi_io_avg10": (25.0, 50.0),
    "fleet_lkg_count": (200, 1000),
    "kanban_loose_objects": (100_000, 1_000_000),
    "bulk_lock_held_s": (600, 1800),
}

_2HEX = re.compile(r"^[0-9a-f]{2}$")


def _pct(used: float, total: float) -> float:
    return round(100.0 * used / total, 1) if total else 0.0


# ---------------------------------------------------------------------------
# bulk-lock age (2026-10-06: a Type=simple daemon wrapped in bulk-serial.sh held
# /run/user/$UID/hermes-bulk.lock for ~26h; every other bulk job waited 5 min
# and skipped, unnoticed). Detect how long the lock has been held.
# ---------------------------------------------------------------------------

def _bulk_lock_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / BULK_LOCK_NAME


def _read_btime(proc_root: Path = Path("/proc")) -> int:
    """Boot time (epoch) from /proc/stat, or 0 if unavailable."""
    try:
        for line in (proc_root / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return int(line.split()[1])
    except Exception:  # noqa: BLE001
        pass
    return 0


def _pid_start_epoch(pid: int, proc_root: Path = Path("/proc"),
                     btime: int | None = None) -> float | None:
    """Process start time as epoch seconds, from /proc/<pid>/stat field 22."""
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
        # field 2 (comm) may contain spaces/parens; slice after the last ')'
        fields = stat.rsplit(")", 1)[1].split()
        starttime = int(fields[19])  # field 22 overall -> index 19 after the slice
        hz = os.sysconf("SC_CLK_TCK")
        if btime is None:
            btime = _read_btime(proc_root)
        return btime + starttime / hz
    except Exception:  # noqa: BLE001
        return None


def _parse_lslocks(stdout: str, lock: Path, now: float) -> tuple[int | None, float | None]:
    """(holder_pid, held_seconds) for *lock* from `lslocks --json`."""
    try:
        data = json.loads(stdout)
    except Exception:  # noqa: BLE001
        return None, None
    for entry in (data.get("locks") or []):
        if str(entry.get("path")) != str(lock):
            continue
        pid = entry.get("pid")
        start = entry.get("start") or 0
        held = max(0.0, now - float(start)) if start else None
        return (int(pid) if pid is not None else None), held
    return None, None


def _parse_proc_locks(text: str, inode: int) -> int | None:
    """Holder PID for *inode* from /proc/locks, or None."""
    for line in text.splitlines():
        # "1: POSIX  ADVISORY  WRITE 4242 00:18:123456 0 EOF"
        parts = line.split()
        if len(parts) < 6:
            continue
        try:
            if int(parts[5].split(":")[-1]) == inode:
                return int(parts[4])
        except ValueError:
            continue
    return None


def _bulk_lock_holder(lock: Path,
                      proc_root: Path = Path("/proc")) -> tuple[int | None, float | None]:
    """Best-effort (holder_pid, held_seconds) for the bulk lock, or (None, None)."""
    if not lock.exists():
        return None, None
    now = time.time()
    pid: int | None = None
    held: float | None = None
    # 1) lslocks --json (util-linux >= 2.37) is the cheapest holder lookup, but
    #    it reports start=0 for flock(2) locks, so it often only gives the PID.
    try:
        p = subprocess.run(["lslocks", "--json", "-o", "PID,START,PATH"],
                           capture_output=True, text=True, timeout=10)
        if p.returncode == 0 and (p.stdout or "").strip():
            pid, held = _parse_lslocks(p.stdout, lock, now)
    except Exception:  # noqa: BLE001
        pass
    # 2) fallback: match the lock inode in /proc/locks if lslocks found nothing.
    if pid is None:
        try:
            ino = lock.stat().st_ino
            pid = _parse_proc_locks((proc_root / "locks").read_text(), ino)
        except Exception:  # noqa: BLE001
            pid = None
    # 3) no exact lock start -> approximate with the holder process's start.
    if pid is not None and held is None:
        started = _pid_start_epoch(pid, proc_root)
        if started:
            held = max(0.0, now - started)
    return pid, held


# ---------------------------------------------------------------------------
# bulk-serial structural guard: wrapping a long-running unit holds the lock
# forever. Only `Type=oneshot` jobs may go through bulk-serial.sh.
# ---------------------------------------------------------------------------

BULK_SERIAL_MARKER = "bulk-serial.sh"
BULK_SERIAL_OK_TYPES = {"oneshot"}


def _bulk_wrap_violations(entries: list[dict]) -> list[dict]:
    """Filter scanned drop-ins down to those wrapping a long-running unit."""
    out = []
    for e in entries:
        unit_type = (e.get("type") or "").lower()
        if unit_type and unit_type not in BULK_SERIAL_OK_TYPES:
            out.append(e)
    return out


def _unit_type(unit: str) -> str:
    try:
        p = subprocess.run(["systemctl", "--user", "show", "-p", "Type", "--value", unit],
                           capture_output=True, text=True, timeout=5)
        return (p.stdout or "").strip().lower()
    except Exception:  # noqa: BLE001
        return ""


def _scan_bulk_wrap_dropins(user_dir: Path, type_of=None) -> list[dict]:
    """Find enabled ``*.service.d/*.conf`` drop-ins that run bulk-serial.sh."""
    if type_of is None:
        type_of = _unit_type
    entries: list[dict] = []
    try:
        for conf in sorted(user_dir.glob("*.service.d/*.conf")):
            try:
                text = conf.read_text()
            except Exception:  # noqa: BLE001
                continue
            if BULK_SERIAL_MARKER not in text:
                continue
            unit = conf.parent.name[:-2]  # strip the trailing ".d"
            entries.append({"unit": unit, "dropin": str(conf), "type": type_of(unit)})
    except Exception:  # noqa: BLE001
        pass
    return entries


def collect(
    hermes: Path = HERMES,
    fleet_lkg: Path = FLEET_LKG,
    kanban_repo: Path = KANBAN_REPO,
    state_db: Path = STATE_DB,
    bulk_lock: Path | None = None,
    proc_root: Path = Path("/proc"),
    systemd_user_dir: Path | None = None,
) -> dict:
    facts: dict = {}

    # disk + inodes on the Hermes filesystem
    try:
        du = shutil.disk_usage(str(hermes))
        facts["disk_total_gb"] = round(du.total / 1e9, 1)
        facts["disk_free_gb"] = round(du.free / 1e9, 1)
        facts["disk_used_pct"] = _pct(du.used, du.total)
    except Exception as exc:  # noqa: BLE001
        facts["disk_error"] = str(exc)
    try:
        sv = os.statvfs(str(hermes))
        total = sv.f_files
        free = sv.f_ffree
        facts["inode_total"] = total
        facts["inode_free"] = free
        facts["inode_used_pct"] = _pct(total - free, total)
    except Exception as exc:  # noqa: BLE001
        facts["inode_error"] = str(exc)

    # storage-wedge signal (2026-10-09): D-state procs + a network fs under $HOME.
    # A dead sshfs mounted under $HOME returned EIO / hung in D-state; this makes
    # the wedge alertable (reads /proc only — never I/O into a path).
    try:
        import glob as _glob
        ds = 0
        for st in _glob.glob("/proc/[0-9]*/stat"):
            try:
                data = Path(st).read_text()
                rp = data.rfind(")")
                if data[rp + 2:rp + 3] == "D":
                    ds += 1
            except Exception:  # noqa: BLE001
                continue
        facts["d_state_count"] = ds
    except Exception as exc:  # noqa: BLE001
        facts["d_state_error"] = str(exc)
    try:
        net: list[str] = []
        home = os.path.expanduser("~")
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            if " - " not in line:
                continue
            left, right = line.split(" - ", 1)
            fs = right.split(" ", 1)[0]
            fields = left.split()
            mp = fields[4] if len(fields) > 4 else ""
            if fs in ("fuse.sshfs", "nfs", "nfs4", "cifs", "smb3", "9p",
                      "ceph", "glusterfs", "autofs") and (
                    mp.startswith(home) or mp.startswith("/mnt")):
                net.append(f"{fs}:{mp}")
        facts["network_mounts"] = net
        facts["network_mount_wedged"] = bool(net)
    except Exception as exc:  # noqa: BLE001
        facts["mount_error"] = str(exc)

    # load + swap
    try:
        facts["load1"] = round(os.getloadavg()[0], 2)
        facts["nproc"] = os.cpu_count() or 1
        facts["load_per_cpu"] = round(facts["load1"] / facts["nproc"], 2)
    except Exception as exc:  # noqa: BLE001
        facts["load_error"] = str(exc)
    try:
        mem: dict = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, v = line.partition(":")
            mem[k.strip()] = int(v.strip().split()[0])
        total = mem.get("SwapTotal", 0)
        free = mem.get("SwapFree", 0)
        facts["swap_total_mb"] = total // 1024
        facts["swap_used_pct"] = _pct(total - free, total)
        facts["mem_avail_mb"] = mem.get("MemAvailable", 0) // 1024
    except Exception as exc:  # noqa: BLE001
        facts["swap_error"] = str(exc)

    # PSI pressure (2026-10-08: memory/IO stalls masquerading as provider faults)
    try:
        def _psi_avg10(path: str):
            for line in Path(path).read_text().splitlines():
                if line.startswith("some "):
                    for tok in line.split():
                        if tok.startswith("avg10="):
                            return float(tok.split("=", 1)[1])
            return None
        facts["psi_mem_avg10"] = _psi_avg10("/proc/pressure/memory")
        facts["psi_io_avg10"] = _psi_avg10("/proc/pressure/io")
    except Exception as exc:  # noqa: BLE001
        facts["psi_error"] = str(exc)

    # LKG leak
    try:
        if fleet_lkg.is_dir():
            facts["fleet_lkg_count"] = sum(1 for d in fleet_lkg.iterdir() if d.is_dir())
        else:
            facts["fleet_lkg_count"] = 0
    except Exception as exc:  # noqa: BLE001
        facts["fleet_lkg_error"] = str(exc)

    # kanban loose objects (bounded: git count-objects can be slow on millions)
    objects = kanban_repo / ".git" / "objects"
    try:
        if objects.is_dir():
            facts["kanban_loose_dirs"] = sum(1 for d in objects.iterdir() if _2HEX.match(d.name))
        facts["kanban_gc_pid"] = (kanban_repo / ".git" / "gc.pid").exists()
        facts["kanban_rebase_in_progress"] = (kanban_repo / ".git" / "rebase-merge").exists() or (
            kanban_repo / ".git" / "rebase-apply"
        ).exists()
    except Exception as exc:  # noqa: BLE001
        facts["kanban_error"] = str(exc)
    try:
        p = subprocess.run(
            ["git", "-C", str(kanban_repo), "count-objects", "-v"],
            capture_output=True, text=True, timeout=25,
        )
        for line in (p.stdout or "").splitlines():
            if line.startswith("count:"):
                facts["kanban_loose_objects"] = int(line.split()[1])
            elif line.startswith("packs:"):
                facts["kanban_packs"] = int(line.split()[1])
    except Exception as exc:  # noqa: BLE001
        facts["kanban_count_error"] = f"{type(exc).__name__}: {exc}"

    # state.db health
    sd = state_db
    try:
        if sd.exists():
            with open(sd, "rb") as fh:
                header = fh.read(16)
            facts["state_db_header_ok"] = header == b"SQLite format 3\x00"
            facts["state_db_size_mb"] = round(sd.stat().st_size / 1e6, 1)
            facts["state_db_journal_file"] = (sd.parent / (sd.name + "-journal")).exists()
            import sqlite3

            conn = sqlite3.connect(f"file:{sd}?mode=ro", uri=True, timeout=1.0)
            try:
                facts["state_db_journal_mode"] = str(
                    conn.execute("PRAGMA journal_mode").fetchone()[0]
                ).lower()
            finally:
                conn.close()
        else:
            facts["state_db_missing"] = True
    except Exception as exc:  # noqa: BLE001
        facts["state_db_error"] = f"{type(exc).__name__}: {exc}"

    # bulk lock held too long (2026-10-06: a Type=simple daemon held it ~26h)
    try:
        lock = bulk_lock or _bulk_lock_path()
        facts["bulk_lock_path"] = str(lock)
        pid, held = _bulk_lock_holder(lock, proc_root)
        if pid is not None:
            facts["bulk_lock_holder_pid"] = pid
            if held is not None:
                facts["bulk_lock_held_s"] = round(held, 1)
    except Exception as exc:  # noqa: BLE001
        facts["bulk_lock_error"] = f"{type(exc).__name__}: {exc}"

    # bulk-serial wrapping a long-running unit (holds the lock forever)
    try:
        user_dir = systemd_user_dir or Path(os.path.expanduser("~/.config/systemd/user"))
        entries = _scan_bulk_wrap_dropins(user_dir)
        if entries:
            facts["bulk_wrap_units"] = sorted(e["unit"] for e in entries)
        facts["bulk_wrap_violations"] = [e["unit"] for e in _bulk_wrap_violations(entries)]
    except Exception as exc:  # noqa: BLE001
        facts["bulk_wrap_error"] = f"{type(exc).__name__}: {exc}"
    return facts


def evaluate(facts: dict, thresholds: dict | None = None) -> list[dict]:
    t = thresholds or THRESHOLDS
    findings: list[dict] = []

    def add(sev: str, key: str, msg: str) -> None:
        findings.append({"severity": sev, "key": key, "message": msg})

    def level(key: str, value) -> str | None:
        warn, crit = t[key]
        if value is None:
            return None
        if value >= crit:
            return "critical"
        if value >= warn:
            return "warn"
        return None

    for key, label, unit in (
        ("disk_used_pct", "disk used", "%"),
        ("inode_used_pct", "inode used", "%"),
        ("load_per_cpu", "load/cpu", ""),
        ("swap_used_pct", "swap used", "%"),
        ("psi_mem_avg10", "memory PSI some avg10", "%"),
        ("psi_io_avg10", "io PSI some avg10", "%"),
        ("fleet_lkg_count", "fleet_lkg snapshots", ""),
        ("kanban_loose_objects", "kanban loose git objects", ""),
    ):
        v = facts.get(key)
        if v is None:
            continue
        sev = level(key, v)
        if sev:
            add(sev, key, f"{label} {v}{unit}")

    mav = facts.get("mem_avail_mb")
    if isinstance(mav, int):
        if mav < 512:
            add("critical", "mem_available", f"MemAvailable {mav}MB (< 512)")
        elif mav < 1024:
            add("warn", "mem_available", f"MemAvailable {mav}MB (< 1024)")

    ds = facts.get("d_state_count")
    if isinstance(ds, int):
        sev = level("d_state_count", ds)
        if sev:
            add(sev, "d_state_count", f"D-state processes {ds}")
    if facts.get("network_mount_wedged"):
        add("warn", "network_mount",
            "network fs mounted under $HOME: "
            + ", ".join(facts.get("network_mounts") or []))

    if facts.get("state_db_header_ok") is False:
        add("critical", "state_db_header", "state.db has a non-SQLite header (malformed)")
    if facts.get("state_db_missing"):
        add("critical", "state_db_missing", "manager state.db is missing")
    if facts.get("state_db_error"):
        add("warn", "state_db_error", f"state.db probe failed: {facts['state_db_error']}")
    if facts.get("state_db_journal_mode") == "delete":
        add("warn", "state_db_journal_mode", "state.db is in DELETE journal mode (reader-blocks-writer)")
    if facts.get("kanban_gc_pid"):
        add("warn", "kanban_gc_pid", "stale hermes-kanban .git/gc.pid present (crashed gc?)")
    if facts.get("kanban_rebase_in_progress"):
        add("warn", "kanban_rebase", "hermes-kanban has an in-progress rebase (stuck sync?)")
    if facts.get("kanban_count_error"):
        add("warn", "kanban_count", f"kanban count-objects failed/slow: {facts['kanban_count_error']}")

    held = facts.get("bulk_lock_held_s")
    if held is not None:
        sev = level("bulk_lock_held_s", held)
        if sev:
            pid = facts.get("bulk_lock_holder_pid", "?")
            add(sev, "bulk_lock_held",
                f"bulk lock held {int(held)}s by pid {pid} "
                f"(long/daemon bulk job? check `lslocks | grep hermes-bulk`)")
    if facts.get("bulk_wrap_violations"):
        add("critical", "bulk_serial_type",
            "long-running unit wrapped by bulk-serial (holds the lock forever): "
            + ", ".join(facts["bulk_wrap_violations"]))
    return findings


def _alert(findings: list[dict], host: str) -> None:
    """Post a short, rate-limited alert to the operator when there are findings.

    Reuses scripts/fleet/operator_alert.py (never raises; a node without the
    relay/key is a no-op). Looks beside this script, then in the Hermes scripts
    dir.
    """
    if not findings:
        return
    try:
        here = Path(__file__).resolve().parent
    except NameError:
        here = HERMES / "scripts"
    helper = None
    for cand in (here / "operator_alert.py", HERMES / "scripts" / "operator_alert.py"):
        if cand.exists():
            helper = cand
            break
    if helper is None:
        return
    text = "; ".join(f"{f['key']}={f['message']}" for f in findings)
    verb = "CRITICAL" if any(f["severity"] == "critical" for f in findings) else "warn"
    try:
        subprocess.run(
            [sys.executable, str(helper), "--topic", "resource-tripwire",
             "--text", f"{verb} {host}: {text[:900]}", "--cooldown", "3600"],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:  # noqa: BLE001
        pass


def maybe_gc_kanban(facts: dict) -> str:
    """Act on the kanban loose-object signal: run a bounded gc above threshold.

    Returns a short status string. Never raises. The shipped kanban_gc.sh only
    packs when loose >= KANBAN_GC_THRESHOLD and is serialized (flock) with the
    nightly kanban-gc.timer, so this cannot pile up.
    """
    if os.environ.get("RESOURCE_TRIPWIRE_GC", "1") == "0":
        return "disabled"
    loose = facts.get("kanban_loose_objects")
    if not isinstance(loose, int) or loose < KANBAN_GC_THRESHOLD:
        return f"below-threshold({loose})"
    if not KANBAN_GC_SCRIPT.exists():
        return f"script-missing:{KANBAN_GC_SCRIPT}"
    try:
        r = subprocess.run(
            [str(KANBAN_GC_SCRIPT), "--repo", str(KANBAN_REPO), "--if-needed"],
            capture_output=True, text=True, timeout=900,
        )
        return f"ran rc={r.returncode}"
    except Exception as exc:  # noqa: BLE001
        return f"error:{type(exc).__name__}"


def _write(payload: dict) -> None:
    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        tmp = OUT.with_suffix(OUT.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=1))
        tmp.replace(OUT)
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    facts = collect()
    findings = evaluate(facts)
    # Act, don't just warn (2026-10-06): trigger the bounded gc when the kanban
    # loose-object count crosses the threshold. `--no-gc` keeps it report-only.
    gc_status = "skipped"
    if "--no-gc" not in argv:
        gc_status = maybe_gc_kanban(facts)
    payload = {
        "ts": int(__import__("time").time()),
        "host": os.uname().nodename,
        "facts": facts,
        "findings": findings,
        "kanban_gc": gc_status,
        "critical": sum(1 for f in findings if f["severity"] == "critical"),
        "warn": sum(1 for f in findings if f["severity"] == "warn"),
    }
    _write(payload)
    if "--alert" in argv:
        _alert(findings, payload["host"])
    if "--json" in argv:
        print(json.dumps(payload, indent=2))
        return 0
    # --quiet: emit nothing when healthy, so a cron job only delivers on
    # findings (no "OK" noise every tick).
    quiet = "--quiet" in argv
    for f in findings:
        print(f"[{f['severity'].upper()}] {f['key']}: {f['message']}")
    if not findings and not quiet:
        print("resource-tripwire: OK")
    if "--strict" in argv:
        if payload["critical"]:
            return 2
        if payload["warn"]:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
