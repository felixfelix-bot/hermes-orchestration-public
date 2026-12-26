#!/usr/bin/env python3
"""fleet_health.py — outcome-relative health + efficiency signal for the fleet.

Extends the raw heartbeat with an EFFICIENCY dimension: is the current spend
justified by the output being produced? Output = kanban completions + PR merges
(``fleet_outcomes.json`` gauge). Spend = cost from ``zai_usage.db.api_calls``.
``waste_ratio`` = current cost-per-unit / trailing median cost-per-unit.

Writes ``~/.hermes/bot/fleet_health.json`` (consumed by system-bleed-guard.py's
efficiency detector and fleet_arbiter.py) and, with ``--push``, publishes a
signed JSON event to the shared OrangeSync group for peer/operator visibility.

Pure stdlib. Never raises; each metric falls back safe.

Usage:
  fleet_health.py                 # compute + write
  fleet_health.py --json          # print
  fleet_health.py --push          # also publish signed event to buzz
"""
from __future__ import annotations

import glob
import json
import os
import statistics
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
OUT = BOT / "fleet_health.json"
HISTORY = BOT / "fleet_health_history.json"
HEADROOM_SAMPLES = BOT / "headroom_samples.json"
OUTCOMES = BOT / "fleet_outcomes.json"
USAGE_DB = BOT / "zai_usage.db"
FLEET_CFG = BOT / "fleet.json"
OPS_CFG = BOT / "hermes_ops.json"
BOARDS_GLOB = str(HERMES / "kanban" / "boards" / "*" / "kanban.db")

WINDOW_S = 3600
HISTORY_KEEP = 168            # 7 days of hourly buckets
HEADROOM_KEEP = 96            # local headroom samples retained (5-min cadence -> 8h)
HEADROOM_HIST = 48            # headroom samples published to peers (-> 4h)
COST_PER_UNIT_FLOOR = 0.02    # $ floor so a zero-baseline can't divide by ~0
SPEND_WASTE_FLOOR = 0.10      # below this spend/hr we never call it waste
STATIC_WASTE_CEIL = 25.0      # cap the no-output ratio for sanity

# --- P2 signals: swap THRASH (a RATE) + metered internet DRAIN --------------
# SPEC AMENDMENT (manager 2026-10-13). The operator asked two questions this
# collector could not answer:
#   * "is the swap THRASHING?" — swap_used_mb is a VOLUME. High volume with
#     zero page-in/out is *parked* memory, not thrashing (2026-10-13: node-e
#     showed "swap 2 GB used" while vmstat si/so == 0/0, and the volume metric
#     nearly ruled the node out of a converge). We publish the RATE.
#   * "how much is the metered link draining?" — bandwidth.json holds the budget
#     but nothing joined the byte counters to it. We join them per cycle, and we
#     mark UNMETERED nodes explicitly (a VPS's "0 GB" is not "not applicable").
VMSTAT = Path("/proc/vmstat")
NETDEV = Path("/proc/net/dev")
BW_CFG = BOT / "bandwidth.json"
SIGNAL_SAMPLES = BOT / "fleet_signal_samples.json"

# Set by --read-only (or FLEET_HEALTH_READ_ONLY=1): compute and report, but never
# append to the SHARED sample ring. The fleet agent invokes this collector from
# ExecStartPre just to refresh fleet_health.json; letting that invocation also
# record samples made a second writer mutate another collector's baselines.
READ_ONLY = bool(os.environ.get("FLEET_HEALTH_READ_ONLY"))
MIB = 1024 * 1024

SWAP_WARN_MB_S = 0.5          # MiB/s of page-in/out above which we call it warn
SWAP_CRIT_MB_S = 5.0          # MiB/s above which it is critical
SWAP_MIN_WINDOW_S = 20        # below this a delta is timer noise
SWAP_MAX_WINDOW_S = 1800      # beyond this the "rate" is meaningless -> invalid
SWAP_PAGE_SIZE = 4096         # /proc/vmstat pswpin/pswpout are in 4 KiB pages

# How many recent samples to retain. This node is sampled by TWO collectors
# (`fleet-health.timer` and role 92's ExecStartPre) on 120 s schedules offset by
# a few seconds, so the immediately-previous sample is often too fresh to be a
# rate; a short history lets us fall back to the newest USABLE baseline instead
# of publishing rate_valid=false on alternating ticks.
SIGNAL_HISTORY_MAX = 8


def _read_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default


def _write_json_atomic(p: Path, payload: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    tmp.replace(p)


def _meminfo() -> dict:
    out = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, _, rest = line.partition(":")
            try:
                out[k.strip()] = int(rest.split()[0])
            except (IndexError, ValueError):
                continue
    except Exception:
        pass
    return out


_NETWORK_FS = ("fuse.sshfs", "nfs", "nfs4", "cifs", "smb3", "9p",
               "ceph", "glusterfs", "autofs")


def _storage_health() -> dict:
    """Storage-wedge signal: D-state count + network mounts under HOME.

    Reads ``/proc`` only (never I/O into a path), so it cannot itself hang on a
    stale mount. 2026-10-09: a dead node-b sshfs mounted under $HOME made every
    access return EIO / hang in D-state; the fleet kept dispatching to the node.
    ``storage_ok=False`` must make the node un-attractive to placement/offload.
    """
    import glob as _glob
    d_state = 0
    try:
        for st in _glob.glob("/proc/[0-9]*/stat"):
            try:
                data = Path(st).read_text()
                rparen = data.rfind(")")
                if data[rparen + 2:rparen + 3] == "D":
                    d_state += 1
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    home = str(Path.home())
    net: list[str] = []
    try:
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            if " - " not in line:
                continue
            left, right = line.split(" - ", 1)
            fstype = right.split(" ", 1)[0]
            fields = left.split()
            mp = fields[4] if len(fields) > 4 else ""
            if fstype in _NETWORK_FS and (mp.startswith(home) or mp.startswith("/mnt")):
                net.append(f"{fstype}:{mp}")
    except Exception:  # noqa: BLE001
        pass
    try:
        writable = HERMES.exists() and os.access(str(HERMES), os.W_OK)
    except Exception:  # noqa: BLE001
        writable = False
    return {
        "d_state_count": d_state,
        "network_mounts": net,
        "storage_ok": bool(writable and not net),
    }


def _read_text(p) -> str:
    try:
        return Path(p).read_text()
    except Exception:  # noqa: BLE001
        return ""


def parse_vmstat(text: str) -> dict:
    """Parse ``/proc/vmstat`` -> ``{counter: int}`` (unknown lines ignored)."""
    out: dict = {}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            out[parts[0]] = int(parts[1])
        except (TypeError, ValueError):
            continue
    return out


def _pages_moved(prev, cur) -> int:
    """Non-negative page delta; a counter reset (reboot) yields 0, never < 0."""
    try:
        return max(0, int(cur) - int(prev))
    except (TypeError, ValueError):
        return 0


def swap_thrash(cur: dict, prev, window_s) -> dict:
    """Swap IN/OUT **rates** (MiB/s) over ``window_s`` -> thrash verdict.

    A rate, not a volume. ``swap_used_mb`` being large is only *parked* memory
    unless pages are actually moving; this is what distinguishes the two and is
    why a consumer never has to SSH in to disambiguate (2026-10-13, node-e).

    Fails soft: no usable prior sample, or a window outside
    [SWAP_MIN_WINDOW_S, SWAP_MAX_WINDOW_S], sets ``rate_valid=False`` and
    ``thrashing=False`` rather than inventing a rate.
    """
    out = {"in_mb_s": 0.0, "out_mb_s": 0.0, "window_s": 0.0,
           "rate_valid": False, "thrashing": False, "level": "ok"}
    try:
        w = float(window_s or 0)
    except (TypeError, ValueError):
        w = 0.0
    if not isinstance(prev, dict) or w < SWAP_MIN_WINDOW_S or w > SWAP_MAX_WINDOW_S:
        return out
    delta_in = _pages_moved(prev.get("pswpin"), (cur or {}).get("pswpin"))
    delta_out = _pages_moved(prev.get("pswpout"), (cur or {}).get("pswpout"))
    in_mb_s = delta_in * SWAP_PAGE_SIZE / MIB / w
    out_mb_s = delta_out * SWAP_PAGE_SIZE / MIB / w
    peak = max(in_mb_s, out_mb_s)
    if peak >= SWAP_CRIT_MB_S:
        level = "critical"
    elif peak >= SWAP_WARN_MB_S:
        level = "warn"
    else:
        level = "ok"
    out.update(in_mb_s=in_mb_s, out_mb_s=out_mb_s, window_s=round(w, 1),
               rate_valid=True, thrashing=level != "ok", level=level)
    return out


def parse_netdev(text: str) -> dict:
    """Parse ``/proc/net/dev`` -> ``{iface: (rx_bytes, tx_bytes)}``."""
    out: dict = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        fields = rest.split()
        if len(fields) < 9:
            continue
        try:
            out[iface.strip()] = (int(fields[0]), int(fields[8]))
        except (TypeError, ValueError):
            continue
    return out


def cycle_start_ts(now: float, cycle_day: int) -> float:
    """Epoch of the most recent ``cycle_day`` (1-based) at 00:00 local time.

    Mirrors ``bandwidth_meter.cycle_start_ts`` so the collector's per-cycle join
    lands in the same window the meter bills against.
    """
    dt = datetime.fromtimestamp(now)
    day = max(1, min(28, int(cycle_day or 1)))
    year, month = dt.year, dt.month
    if dt.day < day:
        month -= 1
        if month == 0:
            month, year = 12, year - 1
    return datetime(year, month, day).timestamp()


def _cycle_resets_at(now: float, cycle_day: int) -> str:
    """ISO timestamp of the NEXT cycle reset (start + one month)."""
    dt = datetime.fromtimestamp(cycle_start_ts(now, cycle_day)).astimezone()
    year, month = dt.year, dt.month + 1
    if month > 12:
        year, month = year + 1, 1
    return dt.replace(year=year, month=month).isoformat()


def metered_bandwidth(cur: dict, prev, window_s, cfg, *,
                      cycle_used_bytes=None, draining=None, now=None) -> dict:
    """Metered-link drain: per-interval RATE + per-cycle join to the budget.

    ``cfg`` is ``bandwidth.json``. Metered interfaces come from
    ``metered_interfaces`` (falling back to ``include_interfaces``). When a node
    has NEITHER, the link is **unmetered** (VPS nodes: node-c, node-d)
    and the block says so — ``gb_used`` is ``None``, never ``0``. "zero drain"
    and "not applicable" are different answers.
    """
    cfg = cfg or {}
    ifaces = list(cfg.get("metered_interfaces") or cfg.get("include_interfaces") or [])
    metered = bool(ifaces)
    out = {"metered": metered, "scope": "metered" if metered else "unmetered",
           "metered_interfaces": ifaces, "rx_mb_s": 0.0, "tx_mb_s": 0.0,
           "window_s": 0.0, "gb_used": None, "budget_gb": None,
           "pct_of_budget": None, "budget_state": None,
           "cycle_resets_at": None, "draining_service": None}
    if not metered:
        return out
    try:
        w = float(window_s or 0)
    except (TypeError, ValueError):
        w = 0.0
    if isinstance(prev, dict) and w >= 1:
        rx = tx = 0
        for i in ifaces:
            if i in cur and i in prev:
                rx += max(0, int(cur[i][0]) - int(prev[i][0]))
                tx += max(0, int(cur[i][1]) - int(prev[i][1]))
        out["rx_mb_s"] = rx / MIB / w
        out["tx_mb_s"] = tx / MIB / w
        out["window_s"] = round(w, 1)
    try:
        budget = float(cfg.get("budget_gb"))
    except (TypeError, ValueError):
        budget = 0.0
    if budget:
        out["budget_gb"] = budget
    if cycle_used_bytes is not None:
        used = float(cycle_used_bytes)
        out["gb_used"] = round(used / 1024 ** 3, 3)
        if budget:
            pct = used / (budget * 1024 ** 3) * 100.0
            out["pct_of_budget"] = round(pct, 2)
            warn = float(cfg.get("warn_pct", 70) or 70)
            pause = float(cfg.get("pause_pct", 80) or 80)
            out["budget_state"] = ("pause" if pct >= pause
                                   else "warn" if pct >= warn else "ok")
    ts = float(now if now is not None else time.time())
    out["cycle_resets_at"] = _cycle_resets_at(ts, int(cfg.get("cycle_day", 1) or 1))
    if draining and draining.get("name"):
        try:
            gb = round(int(draining.get("bytes", 0) or 0) / 1024 ** 3, 3)
        except (TypeError, ValueError):
            gb = 0.0
        out["draining_service"] = {"name": draining["name"], "gb": gb}
    return out


def signal_block(prev, vmstat_text: str, netdev_text: str, cfg, *,
                 now=None, cycle_used_bytes=None, draining=None) -> dict:
    """One sampling step: (swap_thrash, bandwidth, next sample).

    Pure w.r.t. the filesystem — the caller persists ``block["sample"]`` and
    feeds it back as ``prev`` next run. That is the whole cross-run state.
    """
    ts = float(now if now is not None else time.time())
    prev = prev if isinstance(prev, dict) else {}
    cur_vm = parse_vmstat(vmstat_text)
    cur_net = parse_netdev(netdev_text)
    try:
        window = ts - float(prev.get("ts"))
    except (TypeError, ValueError):
        window = 0.0
    if window < 0:
        window = 0.0
    swap = swap_thrash(cur_vm, prev.get("vmstat"), window)
    bw = metered_bandwidth(cur_net, prev.get("netdev"), window, cfg,
                           cycle_used_bytes=cycle_used_bytes,
                           draining=draining, now=ts)
    return {
        "sample": {"ts": round(ts, 1), "vmstat": cur_vm, "netdev": cur_net},
        "swap_thrash": swap,
        "bandwidth": bw,
    }


def _cycle_drain(cfg) -> tuple:
    """(cycle_used_bytes, draining) for the metered path, from ``bandwidth.db``.

    Reads the EXISTING meter's samples — ``scope='iface'`` for the budget total,
    ``scope='service'`` for attribution — so collection is reused, not rebuilt.
    Returns ``(None, None)`` for an unmetered or unreadable node.
    """
    if not (cfg.get("metered_interfaces") or cfg.get("include_interfaces")):
        return None, None
    db = HERMES / "state" / "bandwidth.db"
    if not db.exists():
        return None, None
    ifaces = list(cfg.get("metered_interfaces") or cfg.get("include_interfaces") or [])
    try:
        start = cycle_start_ts(time.time(), int(cfg.get("cycle_day", 1) or 1))
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        ph = ",".join("?" for _ in ifaces)
        used = conn.execute(
            f"SELECT COALESCE(SUM(rx+tx),0) FROM samples WHERE scope='iface' "
            f"AND ts>=? AND name IN ({ph})", (start, *ifaces)).fetchone()[0]
        row = conn.execute(
            "SELECT name, SUM(rx+tx) FROM samples WHERE scope='service' "
            "AND ts>=? GROUP BY name ORDER BY 2 DESC LIMIT 1", (start,)).fetchone()
        conn.close()
        draining = ({"name": row[0], "bytes": int(row[1] or 0)} if row and row[0]
                    else None)
        return int(used or 0), draining
    except Exception:  # noqa: BLE001
        return None, None


def signal_history(state) -> list:
    """The persisted sample ring, oldest first.

    Accepts BOTH shapes: the current ``{"samples": [...]}`` and the legacy flat
    ``{"ts", "vmstat", "netdev"}`` this file was first shipped as (live nodes
    still hold the flat form, so reading it must not lose the baseline).
    """
    if isinstance(state, dict) and isinstance(state.get("samples"), list):
        return [s for s in state["samples"]
                if isinstance(s, dict) and s.get("ts") is not None]
    if isinstance(state, dict) and state.get("ts") is not None:
        return [state]
    return []


def pick_baseline(samples, now, *, lo=SWAP_MIN_WINDOW_S, hi=SWAP_MAX_WINDOW_S):
    """The newest sample old enough to be a RATE (``lo``), or ``None``.

    Comparing against merely the *previous* sample makes the rate flicker: two
    collectors sample this node on offset 120 s schedules, so one of them always
    sees a few-seconds-old predecessor. Choosing from history yields a usable
    window every tick instead (executed finding, node-e 2026-10-13).
    """
    best = None
    for s in samples or []:
        try:
            age = float(now) - float(s.get("ts"))
        except (TypeError, ValueError):
            continue
        if lo <= age <= hi and (best is None or float(s["ts"]) > float(best["ts"])):
            best = s
    return best


def _signals(now: int, *, record: bool = True) -> dict:
    """Sample, compute the P2 signals, persist the sample ring.

    The baseline is picked from HISTORY (``pick_baseline``), not from the last
    sample: whichever of the two 120 s collectors fires second would otherwise
    measure a few-second delta, below ``SWAP_MIN_WINDOW_S``, and report
    ``rate_valid=False`` — the operator's thrash signal would silently flicker
    (measured on node-e, 2026-10-13).
    """
    try:
        cfg = _read_json(BW_CFG, {})
        samples = signal_history(_read_json(SIGNAL_SAMPLES, {}))
        base = pick_baseline(samples, now)
        used, draining = _cycle_drain(cfg)
        block = signal_block(base or {}, _read_text(VMSTAT), _read_text(NETDEV),
                             cfg, now=now, cycle_used_bytes=used, draining=draining)
        # `record=False` is the READ-ONLY path (MEDIUM, PR #811 review): the agent
        # runs this collector from ExecStartPre purely to refresh the health file,
        # and it must NOT append to the shared sample ring — the ring exists for
        # `fleet-health.timer`'s own cadence, and a second writer mutating it on a
        # different schedule corrupts the rate baselines the other collector
        # depends on. Sampling for a reading and recording a sample are different
        # acts, so they are now different code paths.
        if record:
            ring = (samples + [block["sample"]])[-SIGNAL_HISTORY_MAX:]
            _write_json_atomic(SIGNAL_SAMPLES, {"samples": ring})
        return {"swap_thrash": block["swap_thrash"], "bandwidth": block["bandwidth"]}
    except Exception:  # noqa: BLE001
        return {"swap_thrash": {"thrashing": False, "rate_valid": False, "level": "ok"},
                "bandwidth": {"metered": False, "scope": "unmetered"}}


def _system() -> dict:
    import shutil
    mem = _meminfo()
    total = mem.get("MemTotal", 0)
    avail = mem.get("MemAvailable", mem.get("MemFree", 0))
    swap_total = mem.get("SwapTotal", 0)
    swap_free = mem.get("SwapFree", 0)
    try:
        load1 = os.getloadavg()[0]
    except OSError:
        load1 = 0.0
    nproc = os.cpu_count() or 1
    try:
        du = shutil.disk_usage(str(HERMES))
        disk_free_gb = round(du.free / 1e9, 1)
    except Exception:
        disk_free_gb = 0.0
    # authoritative live workers = reserved admission slots with a live PID
    workers = 0
    slots = BOT / ".fleet_slots"
    if slots.is_dir():
        for f in slots.glob("*.slot"):
            try:
                os.kill(int(f.stem), 0)
                workers += 1
            except (ProcessLookupError, ValueError):
                continue
            except PermissionError:
                workers += 1
    return {
        "load1": round(load1, 2),
        "load1_per_cpu": round(load1 / nproc, 2),
        "nproc": nproc,
        "mem_total_mb": total // 1024,
        "mem_available_mb": avail // 1024,
        "swap_used_mb": (swap_total - swap_free) // 1024,
        "disk_free_gb": disk_free_gb,
        "hermes_workers": workers,
        **_storage_health(),
    }


def _spend(window_s: int = WINDOW_S) -> dict:
    if not USAGE_DB.exists():
        return {"spend": 0.0, "tokens": 0, "calls": 0}
    try:
        c = sqlite3.connect(f"file:{USAGE_DB}?mode=ro", uri=True, timeout=5)
        row = c.execute(
            "SELECT COALESCE(SUM(cost_usd),0), COALESCE(SUM(total_tokens),0), COUNT(*) "
            "FROM api_calls WHERE ts >= ?",
            (time.time() - window_s,),
        ).fetchone()
        c.close()
        return {"spend": float(row[0] or 0.0), "tokens": int(row[1] or 0),
                "calls": int(row[2] or 0)}
    except Exception:
        return {"spend": 0.0, "tokens": 0, "calls": 0}


def _completions(window_s: int = WINDOW_S) -> int:
    n = 0
    for p in glob.glob(BOARDS_GLOB):
        try:
            c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2)
            r = c.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN ('done','completed') "
                "AND completed_at >= ?",
                (time.time() - window_s,),
            ).fetchone()
            n += int(r[0] or 0)
            c.close()
        except Exception:
            continue
    return n


def _merges() -> int:
    d = _read_json(OUTCOMES, {})
    try:
        return int(d.get("merges_last_hour", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _waste_ratio(spend_1h: float, units_1h: int) -> tuple[float, str, float]:
    """Return (waste_ratio, reason, cost_per_unit)."""
    hist = _read_json(HISTORY, {"buckets": []})
    buckets = hist.get("buckets", [])
    prior_cpu = [b["cost_per_unit"] for b in buckets
                 if b.get("units", 0) > 0 and b.get("cost_per_unit")]
    median_cpu = statistics.median(prior_cpu) if prior_cpu else None

    if units_1h > 0:
        cpu = spend_1h / units_1h
        base = max(median_cpu or cpu, COST_PER_UNIT_FLOOR)
        ratio = cpu / base if base else 1.0
        reason = f"${cpu:.3f}/unit vs median ${base:.3f}"
        return round(ratio, 2), reason, round(cpu, 4)

    # No output in the window.
    if spend_1h < SPEND_WASTE_FLOOR:
        return 0.0, f"idle (${spend_1h:.2f}/hr, 0 units)", 0.0
    base = max(median_cpu or COST_PER_UNIT_FLOOR, COST_PER_UNIT_FLOOR)
    ratio = min(spend_1h / base, STATIC_WASTE_CEIL)
    reason = f"${spend_1h:.2f}/hr with 0 units (median ${base:.3f}/unit)"
    return round(ratio, 2), reason, 0.0


def _fleet_cap() -> int:
    cap = int(os.environ.get("HERMES_FLEET_CAP", "4") or 4)
    try:
        d = json.loads((BOT / ".fleet_cap").read_text())
        c = int(d.get("cap", cap))
        if 0 <= c < cap:
            cap = c
    except Exception:
        pass
    return cap


def _fit() -> dict:
    """Local fit profile (repos/capabilities/exclusions/max_class)."""
    return _read_json(BOT / "fleet_fit.json", {})


def headroom_score(h: dict) -> float:
    """Normalized 0..1 spare-capacity score (min across dimensions).

    OPERATOR 2026-09-11 (K.1): the scalar used to decide which node should take
    a heavy task. 0 = saturated, 1 = fully idle.
    """
    if h.get("storage_ok") is False:
        # A wedged/remote storage path (or an unwritable HERMES) makes a node
        # unsuitable for placement/offload no matter how idle it looks.
        return 0.0
    try:
        nproc = float(h.get("nproc", 4) or 4)
        load = float(h.get("load1_per_cpu", 0) or 0)
        mem_total = float(h.get("mem_total_mb", 1) or 1)
        mem_avail = float(h.get("mem_available_mb", 0) or 0)
        workers = float(h.get("hermes_workers", 0) or 0)
        cap = float(h.get("fleet_cap", 4) or 4)
        spare_cpu = max(0.0, min(1.0, 1.0 - load))
        mem_frac = max(0.0, min(1.0, mem_avail / mem_total))
        mem_spare = max(0.0, min(1.0, (mem_frac - 0.10) / 0.50))
        worker_spare = max(0.0, min(1.0, 1.0 - (workers / cap if cap else 1.0)))
        # Phase V6.5 — disk spare so placement/balancing favour the roomy node
        # (<=10G free -> 0, >=100G free -> 1).
        disk_free = float(h.get("disk_free_gb", 0) or 0)
        disk_spare = max(0.0, min(1.0, (disk_free - 10.0) / 90.0))
        return round(min(spare_cpu, mem_spare, worker_spare, disk_spare), 3)
    except Exception:
        return 0.0


def compute() -> dict:
    cfg = _read_json(FLEET_CFG, {})
    sysd = _system()
    spend = _spend()
    comp = _completions()
    merges = _merges()
    units = comp + merges
    ratio, reason, cpu = _waste_ratio(spend["spend"], units)

    health = {
        "node": cfg.get("node") or socket.gethostname(),
        "role": cfg.get("role", "worker"),
        "ts": int(time.time()),
        "iso": datetime.now(timezone.utc).isoformat(),
        **sysd,
        "fleet_cap": _fleet_cap(),
        "spend_1h": round(spend["spend"], 4),
        "tokens_1h": spend["tokens"],
        "calls_1h": spend["calls"],
        "completions_1h": comp,
        "merges_1h": merges,
        "units_1h": units,
        "cost_per_unit": cpu,
        "waste_ratio": ratio,
        "waste_reason": reason,
    }
    fit = _fit()
    if fit:
        health["fit"] = {
            "repos": fit.get("repos", []),
            "languages": fit.get("languages", []),
            "capabilities": fit.get("capabilities", []),
            "exclusions": fit.get("exclusions", []),
            "prefer_classes": fit.get("prefer_classes", []),
            "max_class": fit.get("max_class", "heavy"),
        }
    health["headroom_score"] = headroom_score(health)

    # P2 signals (2026-10-13 spec amendment): swap THRASH rate + metered drain
    # joined to the bandwidth budget. Read from /proc + the existing meter db;
    # the only cross-run state is the sample file this writes.
    health.update(_signals(health["ts"], record=not READ_ONLY))

    # Max-headroom placement (2026-10-12): publish the Kalman-predicted headroom
    # trajectory so peers route on where headroom is GOING. Keep a short local
    # history and expose it (and the gateway-host flag) to the peer health file.
    score = health["headroom_score"]
    hist = _read_json(HEADROOM_SAMPLES, {"samples": []}).get("samples", [])
    if not isinstance(hist, list):
        hist = []
    hist.append({"ts": health["ts"], "headroom": score})
    hist = hist[-HEADROOM_KEEP:]
    try:
        _write_json_atomic(HEADROOM_SAMPLES, {"samples": hist})
    except Exception:
        pass
    health["headroom_hist"] = hist[-HEADROOM_HIST:]
    pred, gateway_host, batch_ok = score, False, True
    try:
        import placement_policy as pp  # type: ignore
        pol = pp.load_policy()
        p = pp.predicted_headroom(hist, pol, pol.get("horizon_s", 60))
        if p is not None:
            pred = p
        gateway_host = pp.is_gateway_host(health["node"], pol)
        batch_ok = pp.batch_eligible(health["node"], pol)
    except Exception:
        pass
    health["headroom_pred_60s"] = pred
    health["gateway_host"] = gateway_host
    health["batch_eligible"] = batch_ok

    # Append hourly bucket (one per clock hour, latest wins) for the baseline.
    hist = _read_json(HISTORY, {"buckets": []})
    bucket = hist.setdefault("buckets", [])
    hour = int(time.time() // 3600)
    bucket = [b for b in bucket if b.get("hour") != hour][-HISTORY_KEEP:]
    bucket.append({"hour": hour, "spend": round(spend["spend"], 4),
                   "units": units, "cost_per_unit": cpu})
    _write_json_atomic(HISTORY, {"buckets": bucket})
    return health


def _nak_path() -> str:
    for cand in (os.path.expanduser("~/.local/bin/nak"), "/usr/local/bin/nak",
                 "/usr/bin/nak"):
        if Path(cand).exists():
            return cand
    return "nak"


def _push_peers(health: dict) -> dict:
    """Copy fleet_health.json to each peer's peers/<node>.health.json over SSH.

    Keeps the raw heartbeat file (peers/<node>.json) untouched; the arbiter
    prefers the richer *.health.json when both exist.
    """
    cfg = _read_json(FLEET_CFG, {})
    node = health["node"]
    body = json.dumps(health, indent=1)
    results = {}
    for peer in cfg.get("peers", []) or []:
        name = peer.get("name") or "peer"
        hosts = peer.get("hosts") or ([peer.get("host")] if peer.get("host") else [])
        user = peer.get("user", "fleet")
        key = os.path.expanduser(peer.get("key", "~/.ssh/id_node-b"))
        ok = False
        for host in hosts:
            if not host:
                continue
            remote = f"{user}@{host}"
            try:
                r = subprocess.run(
                    ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=no",
                     "-o", "ConnectTimeout=8", "-i", key, remote,
                     f"cat > ~/.hermes/bot/peers/{node}.health.json"],
                    input=body, text=True, timeout=20)
                if r.returncode == 0:
                    ok = True
                    break
            except Exception:
                continue
        results[name] = ok
    return results


def _publish(health: dict) -> bool:
    ops = _read_json(OPS_CFG, {})
    nsec = os.path.expanduser(ops.get("node_nsec", "~/.hermes/keys/hermes-ops/node-a.nsec"))
    relay = ops.get("orange_relay", "wss://relay.orangesync.tech")
    group = ops.get("orange_group")
    nsec_path = Path(nsec)
    if not group or not nsec_path.exists():
        return False
    nak = _nak_path()
    try:
        key = nsec_path.read_text().strip()
    except OSError:
        return False
    content = json.dumps({
        "type": "fleet-health",
        "node": health["node"],
        "role": health["role"],
        "ts": health["ts"],
        "load1_per_cpu": health["load1_per_cpu"],
        "mem_available_mb": health["mem_available_mb"],
        "workers": health["hermes_workers"],
        "fleet_cap": health.get("fleet_cap"),
        "headroom_score": health.get("headroom_score"),
        "headroom_pred_60s": health.get("headroom_pred_60s"),
        "gateway_host": health.get("gateway_host"),
        "batch_eligible": health.get("batch_eligible"),
        "spend_1h": health["spend_1h"],
        "units_1h": health["units_1h"],
        "waste_ratio": health["waste_ratio"],
        "waste_reason": health["waste_reason"],
        "storage_ok": health.get("storage_ok"),
        "d_state_count": health.get("d_state_count"),
        "network_mounts": health.get("network_mounts"),
        "swap_thrashing": (health.get("swap_thrash") or {}).get("thrashing"),
        "swap_in_mb_s": (health.get("swap_thrash") or {}).get("in_mb_s"),
        "bandwidth_metered": (health.get("bandwidth") or {}).get("metered"),
        "bandwidth_gb_used": (health.get("bandwidth") or {}).get("gb_used"),
    }, separators=(",", ":"))
    cmd = [nak, "event", "-k", "9", "-c", content,
           "-t", f"h={group}", "-t", "client=hermes-fleet", "-t", "t=fleet-health",
           "--sec", key, "--auth", relay]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        return r.returncode == 0 and "success" in (r.stdout + r.stderr)
    except Exception:
        return False


def _preserve_components(health: dict, prev: dict) -> dict:
    """Carry the component block forward across a resource-health rewrite.

    fleet_component_health.py --merge owns `components`/`components_ts` in
    fleet_health.json; this writer owns the resource fields. A blind overwrite
    used to wipe components, so the guard/dashboard saw none and the
    peers/<node>.health.json copies (and the dead-man state.db watchdog) carried
    none either.
    """
    for k in ("components", "components_ts"):
        if k not in health and k in (prev or {}):
            health[k] = prev[k]
    return health


def main(argv: list[str]) -> int:
    global READ_ONLY
    if "--read-only" in argv:
        READ_ONLY = True
    health = compute()
    _preserve_components(health, _read_json(OUT, {}) or {})
    _write_json_atomic(OUT, health)
    if "--json" in argv:
        print(json.dumps(health, indent=1))
    if "--push" in argv:
        # --no-buzz keeps the SSH peer copy (which every cross-node view needs)
        # while suppressing the Buzz publish (telemetry-flood control).
        buzz = False if "--no-buzz" in argv else _publish(health)
        peers = _push_peers(health)
        print(f"[fleet-health] {health['node']}: waste_ratio={health['waste_ratio']} "
              f"units_1h={health['units_1h']} spend_1h=${health['spend_1h']} "
              f"buzz={buzz} peers={peers}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
