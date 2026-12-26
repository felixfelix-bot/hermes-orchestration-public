#!/usr/bin/env python3
"""cron_guard.py — default-deny permission gate for cron/timer work.

Two classes are gated:

  llm    an action that can wake a model. Denied unless a human approval is
         present (TTL + run count) and the per-day run budget is not exhausted.
  heavy  a build/scan/backup/GC that can saturate the box. Denied unless the
         load/memory/disk floor is met and, where required, an approval exists.

Monitors (balance collectors, health checks, viz) are allowed but still run
under nice/ionice when launched through ``run``.

Policy: ~/.hermes/bot/cron_policy.json
Approvals: ~/.hermes/bot/cron_approved/<job>.json
Log: ~/.hermes/bot/cron_guard.jsonl

Usage:
  cron_guard.py check --job NAME [--class auto|monitor|llm|heavy|unknown]
                      [--command "..."] [--default monitor]
  cron_guard.py run --job NAME [--class ...] -- CMD [ARGS...]
  cron_guard.py approve --job NAME [--ttl 1h] [--runs 1] [--reason "..."]
  cron_guard.py revoke --job NAME
  cron_guard.py list
  cron_guard.py status

Exit codes: check -> 0 allow, 1 deny. run -> 0 on a deliberate skip, otherwise
the wrapped command's status.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

HOME = Path(os.path.expanduser("~"))
BOT = Path(os.environ.get("CRON_GUARD_BOT", HOME / ".hermes" / "bot")).expanduser()
POLICY = Path(os.environ.get("CRON_GUARD_POLICY", BOT / "cron_policy.json")).expanduser()
APPROVALS = Path(os.environ.get("CRON_GUARD_APPROVALS", BOT / "cron_approved")).expanduser()
STATE = Path(os.environ.get("CRON_GUARD_STATE", BOT / "cron_guard_state.json")).expanduser()
LOG = Path(os.environ.get("CRON_GUARD_LOG", BOT / "cron_guard.jsonl")).expanduser()

CLASSES = ("monitor", "llm", "heavy", "unknown")
DEFAULT_POLICY = {
    "version": 1,
    "mode": "enforce",
    "defaults": {
        "monitor": {"allow": True},
        "llm": {"require_approval": True, "max_runs_per_day": 2},
        "heavy": {
            "require_approval": True,
            "max_load_per_cpu": 0.8,
            "min_mem_available_mb": 1024,
            "min_disk_free_gb": 10,
            "max_runtime_s": 3600,
            "max_runs_per_day": 0,
        },
        "unknown": {"allow": False},
    },
    "jobs": {},
}


def _now() -> float:
    return time.time()


def _today() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_policy() -> dict:
    data = _read_json(POLICY, None)
    if not isinstance(data, dict):
        return json.loads(json.dumps(DEFAULT_POLICY))
    # shallow-merge defaults so a partial policy is still safe
    out = json.loads(json.dumps(DEFAULT_POLICY))
    for k, v in data.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def _metrics() -> dict:
    """Current resource metrics. Env overrides exist for hermetic tests."""
    load_env = os.environ.get("CRON_GUARD_LOAD")
    mem_env = os.environ.get("CRON_GUARD_MEM_MB")
    disk_env = os.environ.get("CRON_GUARD_DISK_GB")
    try:
        load = float(load_env) if load_env is not None else os.getloadavg()[0]
    except Exception:
        load = 0.0
    cores = os.cpu_count() or 1
    mem_mb = None
    if mem_env is not None:
        try:
            mem_mb = float(mem_env)
        except Exception:
            mem_mb = None
    if mem_mb is None:
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemAvailable:"):
                    mem_mb = int(line.split()[1]) / 1024.0
                    break
        except Exception:
            mem_mb = None
    disk_gb = None
    if disk_env is not None:
        try:
            disk_gb = float(disk_env)
        except Exception:
            disk_gb = None
    if disk_gb is None:
        try:
            disk_gb = shutil.disk_usage(str(HOME)).free / (1024 ** 3)
        except Exception:
            disk_gb = None
    return {
        "load1": round(float(load), 3),
        "cores": cores,
        "load_per_cpu": round(float(load) / max(1, cores), 3),
        "mem_available_mb": round(mem_mb, 1) if mem_mb is not None else None,
        "disk_free_gb": round(disk_gb, 2) if disk_gb is not None else None,
    }


def _job_cfg(policy: dict, job: str, command: str) -> tuple[str, dict]:
    jobs = policy.get("jobs") or {}
    cfg = jobs.get(job)
    if isinstance(cfg, dict):
        cls = str(cfg.get("class") or "unknown")
        return cls, cfg
    low = (command or "").lower()
    for name, entry in jobs.items():
        if not isinstance(entry, dict):
            continue
        for pat in entry.get("match") or []:
            if pat and pat.lower() in low:
                return str(entry.get("class") or "unknown"), dict(entry, name=name)
    return "unknown", {}


def _approval_path(job: str) -> Path:
    return APPROVALS / f"{job}.json"


def _approval_valid(job: str) -> tuple[bool, dict, str]:
    p = _approval_path(job)
    if not p.exists():
        return False, {}, "no approval"
    rec = _read_json(p, {})
    if not isinstance(rec, dict):
        return False, {}, "unreadable approval"
    try:
        exp = float(rec.get("expires") or 0)
    except Exception:
        return False, rec, "bad approval expiry"
    if exp <= _now():
        return False, rec, "approval expired"
    try:
        runs = int(rec.get("runs_left", 0))
    except Exception:
        runs = 0
    if runs <= 0:
        return False, rec, "approval exhausted"
    return True, rec, "approved"


def _consume_approval(job: str) -> None:
    p = _approval_path(job)
    if not p.exists():
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("r+", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            rec = json.load(fh)
            rec["runs_left"] = max(0, int(rec.get("runs_left", 1)) - 1)
            fh.seek(0)
            fh.truncate()
            json.dump(rec, fh, indent=1, sort_keys=True)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _load_state() -> dict:
    rec = _read_json(STATE, {})
    if not isinstance(rec, dict):
        rec = {}
    today = _today()
    if rec.get("date") != today:
        rec = {"date": today, "runs": {}}
    rec.setdefault("runs", {})
    return rec


def _bump_runs(job: str) -> int:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    lock = STATE.with_suffix(".lock")
    with lock.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            rec = _load_state()
            runs = rec["runs"]
            n = int(runs.get(job, 0)) + 1
            runs[job] = n
            _write_json(STATE, rec)
            return n
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _log(job: str, cls: str, decision: str, reason: str, metrics: dict,
         command: str = "") -> None:
    rec = {
        "ts": _now(),
        "job": job,
        "class": cls,
        "decision": decision,
        "reason": reason,
        **metrics,
        "command": (command or "")[:200],
    }
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                fh.write(json.dumps(rec, separators=(",", ":")), )
                fh.write("\n")
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
    except OSError:
        pass


def evaluate(job: str, cls: str = "auto", command: str = "",
             default: str = "monitor") -> tuple[bool, str, str, dict]:
    """Return (allow, class, reason, metrics). Pure enough for tests."""
    policy = load_policy()
    if cls == "auto" or not cls:
        cls, cfg = _job_cfg(policy, job, command)
        if cls == "unknown" and default in CLASSES:
            cls = default
            cfg = {}
    else:
        cfg = (policy.get("jobs") or {}).get(job) or {}
        if not isinstance(cfg, dict):
            cfg = {}
    metrics = _metrics()
    mode = str(policy.get("mode") or "enforce").lower()
    defaults = policy.get("defaults") or {}
    class_defaults = defaults.get(cls) or {}

    if mode == "report":
        return True, cls, "report-mode", metrics

    if cls == "monitor":
        return True, cls, "monitor", metrics

    if cls == "unknown":
        if class_defaults.get("allow", False):
            return True, cls, "unknown-allowed", metrics
        return False, cls, "unclassified job (default deny)", metrics

    if cls == "llm":
        require = bool(cfg.get("require_approval", class_defaults.get("require_approval", True)))
        ok, rec, why = _approval_valid(job)
        if require and not ok:
            return False, cls, f"llm requires approval ({why})", metrics
        max_runs = int(cfg.get("max_runs_per_day", class_defaults.get("max_runs_per_day", 2)))
        if max_runs > 0:
            runs = int(_load_state().get("runs", {}).get(job, 0))
            if runs >= max_runs:
                return False, cls, f"llm daily run budget exhausted ({runs}/{max_runs})", metrics
        if ok:
            _consume_approval(job)
        _bump_runs(job)
        return True, cls, "llm approved", metrics

    if cls == "heavy":
        require = bool(cfg.get("require_approval", class_defaults.get("require_approval", True)))
        load_exempt = bool(cfg.get("load_exempt", False))
        max_load = float(cfg.get("max_load_per_cpu", class_defaults.get("max_load_per_cpu", 0.8)))
        min_mem = float(cfg.get("min_mem_available_mb", class_defaults.get("min_mem_available_mb", 1024)))
        min_disk = float(cfg.get("min_disk_free_gb", class_defaults.get("min_disk_free_gb", 10)))
        max_runs = int(cfg.get("max_runs_per_day", class_defaults.get("max_runs_per_day", 24)))
        if not load_exempt and metrics["load_per_cpu"] >= max_load:
            return False, cls, f"load {metrics['load_per_cpu']:.2f}/cpu >= {max_load:.2f}", metrics
        if metrics["mem_available_mb"] is not None and metrics["mem_available_mb"] < min_mem:
            return False, cls, f"mem {metrics['mem_available_mb']:.0f}MB < {min_mem:.0f}MB", metrics
        if metrics["disk_free_gb"] is not None and metrics["disk_free_gb"] < min_disk:
            return False, cls, f"disk {metrics['disk_free_gb']:.1f}GB < {min_disk:.0f}GB", metrics
        if require:
            ok, _rec, why = _approval_valid(job)
            if not ok:
                return False, cls, f"heavy requires approval ({why})", metrics
            _consume_approval(job)
        if max_runs > 0:
            runs = int(_load_state().get("runs", {}).get(job, 0))
            if runs >= max_runs:
                return False, cls, f"heavy daily run budget exhausted ({runs}/{max_runs})", metrics
        _bump_runs(job)
        return True, cls, "heavy allowed", metrics

    return False, cls, f"unknown class {cls}", metrics


def _cmd_check(args) -> int:
    allow, cls, reason, metrics = evaluate(
        args.job, args.cls, args.command or "", args.default)
    _log(args.job, cls, "allow" if allow else "deny", reason, metrics, args.command or "")
    if not allow and not args.quiet:
        print(f"cron_guard: DENY job={args.job} class={cls}: {reason}", file=sys.stderr)
    return 0 if allow else 1


def _cmd_run(args) -> int:
    command = list(args.command or [])
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("cron_guard: run needs a command after --", file=sys.stderr)
        return 2
    allow, cls, reason, metrics = evaluate(
        args.job, args.cls, " ".join(command), args.default)
    _log(args.job, cls, "allow" if allow else "skip", reason, metrics, " ".join(command))
    if not allow:
        print(f"cron_guard: SKIP job={args.job} class={cls}: {reason}", file=sys.stderr)
        return 0
    try:
        os.nice(19)
    except Exception:
        pass
    runner = command
    if shutil.which("ionice"):
        runner = ["ionice", "-c3", *runner]
    try:
        timeout = int(args.timeout or 0)
        proc = subprocess.run(runner, timeout=timeout or None, check=False)
        return int(proc.returncode)
    except subprocess.TimeoutExpired:
        print(f"cron_guard: TIMEOUT job={args.job} after {timeout}s", file=sys.stderr)
        return 124


def _parse_ttl(text: str) -> int:
    import re
    m = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", text or "")
    if not m:
        raise SystemExit(f"bad --ttl {text!r}: use e.g. 30m, 2h, 1d")
    n = int(m.group(1))
    return n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _cmd_approve(args) -> int:
    ttl = _parse_ttl(args.ttl)
    rec = {
        "job": args.job,
        "class": args.cls,
        "expires": _now() + ttl,
        "expires_iso": _dt.datetime.fromtimestamp(_now() + ttl, _dt.timezone.utc).isoformat(),
        "runs_left": max(1, int(args.runs)),
        "reason": args.reason or "",
        "approved_by": args.by,
        "approved_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }
    _write_json(_approval_path(args.job), rec)
    print(json.dumps(rec, indent=1))
    return 0


def _cmd_revoke(args) -> int:
    p = _approval_path(args.job)
    if p.exists():
        p.unlink()
        print(f"revoked {args.job}")
    else:
        print(f"no approval for {args.job}")
    return 0


def _cmd_list(args) -> int:
    rows = []
    for p in sorted(APPROVALS.glob("*.json")):
        rec = _read_json(p, {})
        if isinstance(rec, dict):
            rec["valid"], _, rec["why"] = _approval_valid(p.stem)
            rows.append(rec)
    print(json.dumps(rows, indent=1))
    return 0


def _cmd_status(args) -> int:
    policy = load_policy()
    out = {
        "mode": policy.get("mode"),
        "policy": str(POLICY),
        "metrics": _metrics(),
        "jobs": policy.get("jobs") or {},
        "approvals": sorted(p.stem for p in APPROVALS.glob("*.json")),
        "runs_today": _load_state().get("runs", {}),
    }
    print(json.dumps(out, indent=1))
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("check")
    c.add_argument("--job", required=True)
    c.add_argument("--class", dest="cls", default="auto", choices=("auto",) + CLASSES)
    c.add_argument("--command", default="")
    c.add_argument("--default", default="monitor", choices=CLASSES)
    c.add_argument("--quiet", action="store_true")
    c.set_defaults(fn=_cmd_check)

    r = sub.add_parser("run")
    r.add_argument("--job", required=True)
    r.add_argument("--class", dest="cls", default="auto", choices=("auto",) + CLASSES)
    r.add_argument("--default", default="monitor", choices=CLASSES)
    r.add_argument("--timeout", type=int, default=0)
    r.add_argument("command", nargs=argparse.REMAINDER)
    r.set_defaults(fn=_cmd_run)

    a = sub.add_parser("approve")
    a.add_argument("--job", required=True)
    a.add_argument("--class", dest="cls", default="heavy", choices=CLASSES)
    a.add_argument("--ttl", default="1h")
    a.add_argument("--runs", type=int, default=1)
    a.add_argument("--reason", default="")
    a.add_argument("--by", default=os.environ.get("USER", "operator"))
    a.set_defaults(fn=_cmd_approve)

    v = sub.add_parser("revoke")
    v.add_argument("--job", required=True)
    v.set_defaults(fn=_cmd_revoke)

    l = sub.add_parser("list")
    l.set_defaults(fn=_cmd_list)

    s = sub.add_parser("status")
    s.set_defaults(fn=_cmd_status)

    args = ap.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
