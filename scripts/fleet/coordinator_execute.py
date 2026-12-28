#!/usr/bin/env python3
"""coordinator_execute.py — run remote work items leased by the coordinator.

Runs on every idle executor node (node-g, node-e, node-c). The board-owning
node pushes items to `~/.hermes/bot/remote_work/pending/`; this pass:

  1. starts up to `max_workers` pending items as detached workers,
  2. reaps finished workers and writes `done/<lease>.json` (rc + report),
  3. leaves the result for the board owner to collect and apply.

The worker never writes to a kanban board. The owner applies the result
(unblock -> comment -> complete/block), so cross-node runs cannot race the
board's own dispatcher.

Usage:
  coordinator_execute.py --once [--json]
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
WORK = BOT / "remote_work"
CONFIG = BOT / "coordinator_execute.yaml"
FIT = BOT / "fleet_fit.json"
HEARTBEAT = BOT / "fleet_heartbeat.json"
HERMES_BIN = Path(os.environ.get(
    "HERMES_BIN", str(HERMES / "hermes-agent" / "venv" / "bin" / "hermes")))
DEFAULTS = {
    "max_workers": 0,          # 0 = derive from fleet_cap / CPU
    "default_cap": 2,
    "dry_run_workers": False,
    "model": "",
    "max_report_chars": 4000,
    "worker_attempts": 3,
}


def _yaml(path: Path) -> dict:
    try:
        import yaml
        data = yaml.safe_load(path.read_text()) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    cfg.update(_yaml(CONFIG))
    return cfg


def _read(path: Path, default):
    try:
        data = json.loads(path.read_text())
        return data
    except Exception:
        return default


def _write(path: Path, value) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(value, separators=(",", ":")) + "\n")
    tmp.replace(p)


def node_name() -> str:
    try:
        return str(_read(FIT, {}).get("node") or os.uname().nodename).lower()
    except Exception:
        return os.uname().nodename.lower()


def cap(cfg: dict) -> int:
    if int(cfg.get("max_workers") or 0) > 0:
        return int(cfg["max_workers"])
    hb = _read(HEARTBEAT, {})
    for key in ("fleet_cap", "max_workers"):
        try:
            val = int(hb.get(key) or 0)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    fit = _read(FIT, {})
    for key in ("max_workers", "fleet_max_workers"):
        try:
            val = int(fit.get(key) or 0)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return int(cfg.get("default_cap") or 2)


def _alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _workdir(item: dict) -> Path:
    repo = str(item.get("repo") or "").strip()
    for cand in (Path.home() / "repos" / repo, Path(repo),
                 Path(str(item.get("workspace_path") or ""))):
        if repo and cand.is_dir():
            return cand
    # No repo/workspace (answer-only work): use an isolated directory so the
    # worker neither scans nor litters the home dir.
    lease = str(item.get("lease_id") or "scratch")
    d = WORK / "work" / lease
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        home = Path.home()
        return home if home.is_dir() else Path("/tmp")


def _report_text(item: dict, workdir: Path, log: Path, cfg: dict,
                 started_ts: float | None = None) -> str:
    limit = int(cfg.get("max_report_chars") or 4000)
    for cand in (workdir / "REPORT.md", workdir / "PROGRESS.md"):
        try:
            if not cand.is_file():
                continue
            # A shared repo can contain a REPORT.md from a previous task.
            # Only trust one written during this run.
            if started_ts is not None and cand.stat().st_mtime < started_ts - 5:
                continue
            return cand.read_text(errors="replace")[-limit:]
        except Exception:
            pass
    try:
        if log.is_file():
            return log.read_text(errors="replace")[-limit:]
    except Exception:
        pass
    return ""


def _prompt(item: dict) -> str:
    repo = item.get("repo") or item.get("workspace_path") or "$HOME"
    return (
        f"You are an offload worker on node {node_name()}. "
        f"Board: {item.get('board')}. Task: {item.get('title')}.\n"
        f"BUDGET_TASK_ID: {item.get('task_id')}\n"
        f"Repo/workspace: {repo}.\n\n{item.get('body') or ''}\n\n"
        "Do the work directly. Commit and push verified milestones when the "
        "task changes code. Write your FULL final report to REPORT.md in the "
        "working directory BEFORE your final reply. Do not run any `hermes "
        "kanban` write commands and do not modify a kanban board: the owner "
        "node applies your result."
    )


def _spawn(item: dict, cfg: dict) -> dict | None:
    lease = str(item.get("lease_id") or "")
    if not lease:
        return None
    if item.get("stale_allowed") is False:
        print(f"[execute] dropping stale leased item {lease}: "
              f"{item.get('stale_reason') or 'stale'}")
        return None
    prompt = WORK / "prompts" / f"{lease}.txt"
    log = WORK / "logs" / f"{lease}.log"
    rc = WORK / "rc" / lease
    pids = WORK / "pids" / lease
    script = WORK / "scripts" / f"{lease}.sh"
    for d in (prompt.parent, log.parent, rc.parent, pids.parent,
              script.parent):
        d.mkdir(parents=True, exist_ok=True)
    prompt.write_text(_prompt(item))
    workdir = _workdir(item)
    profile = str(item.get("profile") or "worker-base")
    model = str(item.get("model") or cfg.get("model") or "")
    if cfg.get("dry_run_workers"):
        body = (
            "#!/bin/sh\n"
            f"echo 'dry-run offload for {lease}: transport ok' "
            f"> {shlex_quote(str(log))}\n"
            f"echo 0 > {shlex_quote(str(rc))}\n"
        )
    else:
        args = [shlex_quote(str(HERMES_BIN)), "-p", shlex_quote(profile)]
        if model:
            args += ["-m", shlex_quote(model)]
        args += ["chat", "-q", f"\"$(cat {shlex_quote(str(prompt))})\""]
        attempts = max(1, int(cfg.get("worker_attempts") or 1))
        body = (
            "#!/bin/sh\n"
            f"cd {shlex_quote(str(workdir))} || {{ echo 97 > {shlex_quote(str(rc))}; exit 97; }}\n"
            f"HERMES_SESSION_ID=$(printf 'fleet:%s:%s:%s' "
            f"{shlex_quote(node_name())} {shlex_quote(str(item.get('task_id')))} "
            f"{shlex_quote(lease)}); export HERMES_SESSION_ID\n"
            'export PATH="$HOME/.hermes/bin:$PATH"\n'
            "unset HERMES_KANBAN_TASK\n"
            "attempt=0\nrc=1\n"
            f"while [ \"$attempt\" -lt {attempts} ]; do\n"
            f"  {' '.join(args)} > {shlex_quote(str(log))} 2>&1 &\n"
            "  hpid=$!\n"
            f"  echo \"$hpid\" >> {shlex_quote(str(pids))}\n"
            "  wait $hpid\n"
            "  rc=$?\n"
            "  [ \"$rc\" -eq 0 ] && break\n"
            f"  if grep -qiE 'HTTP 401|HTTP 429|HTTP 5[0-9][0-9]|timed out|overloaded|capacity|not processed' {shlex_quote(str(log))}; then\n"
            "    attempt=$((attempt+1)); sleep 8\n"
            "  else\n"
            "    break\n"
            "  fi\n"
            "done\n"
            f"echo $rc > {shlex_quote(str(rc))}\n"
        )
    script.write_text(body)
    script.chmod(0o755)
    try:
        proc = subprocess.Popen(
            ["/bin/sh", str(script)], cwd=str(workdir),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
    except Exception as exc:  # noqa: BLE001
        return {"lease_id": lease, "rc": 96, "summary": f"spawn failed: {exc}",
                "node": node_name(), "board": item.get("board"),
                "task_id": item.get("task_id")}
    return {"lease_id": lease, "pid": proc.pid, "started": time.time(),
            "node": node_name(), "board": item.get("board"),
            "task_id": item.get("task_id"), "item": item}


def shlex_quote(value: str) -> str:
    import shlex
    return shlex.quote(value)


def _finish(rec: dict, cfg: dict) -> dict:
    lease = str(rec.get("lease_id"))
    item = rec.get("item") or {}
    rc_path = WORK / "rc" / lease
    try:
        rc = int(rc_path.read_text().strip())
    except Exception:
        rc = -1
    workdir = _workdir(item)
    log = WORK / "logs" / f"{lease}.log"
    summary = _report_text(item, workdir, log, cfg,
                           started_ts=rec.get("started"))
    worker_pids = []
    try:
        worker_pids = [int(x) for x in
                       (WORK / "pids" / lease).read_text().split()
                       if x.strip().isdigit()]
    except Exception:
        pass
    out = {"lease_id": lease, "board": item.get("board") or rec.get("board"),
           "task_id": item.get("task_id") or rec.get("task_id"),
           "rc": rc, "node": node_name(),
           "worker_pids": worker_pids,
           "summary": summary, "finished_ts": time.time(),
           "elapsed_s": round(time.time() - float(rec.get("started") or 0), 1)}
    _write(WORK / "done" / f"{lease}.json", out)
    return out


def run_once(cfg: dict | None = None) -> dict:
    cfg = cfg or load_config()
    for name in ("pending", "running", "done", "rc", "logs", "scripts",
                 "prompts"):
        (WORK / name).mkdir(parents=True, exist_ok=True)
    limit = cap(cfg)
    started, finished, skipped = [], [], []

    running = {}
    for path in sorted((WORK / "running").glob("*.json")):
        rec = _read(path, None)
        if not isinstance(rec, dict):
            path.unlink(missing_ok=True)
            continue
        running[str(rec.get("lease_id"))] = (path, rec)

    # Reap first so slots free up in the same pass.
    for lease, (path, rec) in list(running.items()):
        pid = int(rec.get("pid") or 0)
        rc_exists = (WORK / "rc" / lease).exists()
        age = time.time() - float(rec.get("started") or 0)
        if _alive(pid) and not rc_exists:
            if age <= float((rec.get("item") or {}).get("max_runtime_s") or 5400):
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        out = _finish(rec, cfg)
        finished.append(out)
        path.unlink(missing_ok=True)
        running.pop(lease, None)

    # Spawn up to the cap.
    for path in sorted((WORK / "pending").glob("*.json")):
        if len(running) >= limit:
            skipped.append(path.name)
            continue
        item = _read(path, None)
        if not isinstance(item, dict):
            path.unlink(missing_ok=True)
            continue
        rec = _spawn(item, cfg)
        if not rec:
            path.unlink(missing_ok=True)
            continue
        lease = str(item.get("lease_id"))
        if rec.get("rc") == 96:
            _write(WORK / "done" / f"{lease}.json", rec)
            path.unlink(missing_ok=True)
            finished.append(rec)
            continue
        _write(WORK / "running" / f"{lease}.json", rec)
        path.unlink(missing_ok=True)
        running[lease] = (WORK / "running" / f"{lease}.json", rec)
        started.append(lease)

    return {"node": node_name(), "cap": limit, "started": started,
            "finished": finished, "pending_left": skipped,
            "running": sorted(running)}


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Execute remote leased work")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    out = run_once()
    if args.json:
        print(json.dumps(out, indent=1, default=str))
    else:
        print(f"node={out['node']} cap={out['cap']} "
              f"started={len(out['started'])} "
              f"finished={len(out['finished'])} "
              f"running={len(out['running'])}")
        for rec in out["finished"]:
            print(f"  done {rec.get('board')}/{rec.get('task_id')} "
                  f"rc={rec.get('rc')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
