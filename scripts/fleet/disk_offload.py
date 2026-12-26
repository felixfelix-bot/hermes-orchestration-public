#!/usr/bin/env python3
"""disk_offload.py — guarded cold-data offload to the node's declared store.

Complements ``guarded_reaper.py`` (regenerable build dirs) and
``worktree_quarantine.py`` (orphan worktrees): this moves the *cold data* the
disk survey classifies ``offload`` to the node's external store, sha256-verifies
the copy, then replaces the local dir with a symlink (so paths keep resolving).

Safety (the 2026-09-23 incident): every candidate is passed through
``offload_guard.py --check`` first, which hard-refuses project/build/dev/state
trees (``repos``, ``.hermes``, ``.local``, ``worktrees``, ``toolchains``,
``.venv``, ...). Dry-run is the default; ``--apply`` performs the move.

The store is declared per node (``disk_offload_store_mount`` in inventory, e.g.
``/mnt/cw-store``). With no store configured the tier is a safe no-op.

Usage:
  disk_offload.py [--policy ~/.hermes/bot/disk_offload.json]
                  [--survey ~/.hermes/bot/disk_survey.json]
                  [--store /mnt/cw-store] [--out ...] [--apply] [--dry-run]
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

# Candidate safety classes (mirror disk_survey.py).
SAFE = "safe-delete"
QUARANTINE = "quarantine"
RETAIN = "retain-prune"
REVIEW = "review"

# survey safety -> plan class (only QUARANTINE is safe to offload).
PLAN_CLASS = {SAFE: "safe-delete", RETAIN: "retain-prune",
              QUARANTINE: "offload", REVIEW: "review"}

DEFAULTS = {
    "enabled": False,
    "store_mount": "",
    "store_subdir": "cw-offload",
    "store_sentinel": ".cw-store",
    "require_mount": True,
    "classes": ["offload"],
    "idle_days": 7,
    "min_size_mb": 200,
    "verify": True,
    "exclude": ["node_modules/", "target/", ".pio/", ".venv/",
                "__pycache__/", ".cache/"],
    # Refresh the disk survey (its source) before selecting candidates, so the
    # offload tier is fed even when no survey cron exists on the node.
    # survey_config = the POLICY file; survey_out = the generated REPORT. They
    # must be DIFFERENT paths, or the freshness check is satisfied by the policy
    # file's own mtime and select() sees the policy (0 candidates) — the
    # 2026-10-12 starvation bug.
    "survey_script": "~/.hermes/scripts/disk_survey.py",
    "survey_config": "~/.hermes/bot/disk_survey.json",
    "survey_out": "~/.hermes/bot/disk_survey_report.json",
    "survey_max_age_s": 86400,
}


def _load_guard():
    spec = importlib.util.spec_from_file_location(
        "offload_guard", Path(__file__).resolve().parent / "offload_guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_guard = _load_guard()


def _expand(p: str) -> str:
    return os.path.expanduser(os.path.expandvars(p))


def is_protected_path(path: str) -> bool:
    return bool(_guard.is_protected(path))


def select(survey: dict, policy: dict) -> list[dict]:
    """Offload-class survey candidates >= min_size_mb, largest first."""
    min_mb = int(policy.get("min_size_mb", 200))
    classes = set(policy.get("classes", ["offload"]))
    out = []
    for c in survey.get("candidates", []):
        cls = PLAN_CLASS.get(c.get("safety"))
        if cls not in classes:
            continue
        if int(c.get("mb", 0)) < min_mb:
            continue
        out.append({"path": c["path"], "mb": int(c["mb"]), "class": cls,
                    "action": f"offload to {policy.get('store_subdir', 'store')}"})
    out.sort(key=lambda x: -x["mb"])
    return out


def eligible(path: str, policy: dict, now: float | None = None,
             mtime: float | None = None) -> tuple[bool, str]:
    """Whether *path* has been untouched for >= idle_days."""
    now = time.time() if now is None else now
    if mtime is None:
        try:
            mtime = os.stat(_expand(path)).st_mtime
        except OSError:
            return False, "missing"
    idle = (now - mtime) / 86400.0
    if idle < float(policy.get("idle_days", 7)):
        return False, f"idle={idle:.1f}d<{policy.get('idle_days', 7)}d"
    return True, f"idle={idle:.1f}d"


def dest_for(store_mount: str, store_subdir: str, name: str) -> str:
    return f"{store_mount.rstrip('/')}/{store_subdir.strip('/')}/{name}"


def survey_fresh(path: str, max_age_s: float, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    try:
        return (now - os.stat(_expand(path)).st_mtime) <= max_age_s
    except OSError:
        return False


def refresh_survey(policy: dict, survey_path: str) -> bool:
    """Regenerate the survey via disk_survey.py; False if unavailable/failed."""
    script = _expand(policy.get("survey_script", DEFAULTS["survey_script"]))
    if not os.path.exists(script):
        return False
    args = ["python3", script, "--out", _expand(survey_path)]
    cfg = _expand(policy.get("survey_config", DEFAULTS["survey_config"]))
    if cfg and os.path.exists(cfg):
        args += ["--config", cfg]
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=1800).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def store_ready(store_mount: str, policy: dict | None = None) -> bool:
    """Whether the store is usable.

    Fails closed (the 2026-10-09 incident): unless ``require_mount`` is false, the
    path must be an actual mount (``os.path.ismount``) carrying the sentinel
    (`.cw-store`) — so a disconnected USB drive / empty mountpoint is never
    written into as if it were the store.
    """
    p = _expand(store_mount)
    if not p or not os.path.isdir(p):
        return False
    policy = policy or {}
    if policy.get("require_mount", DEFAULTS["require_mount"]):
        if not os.path.ismount(p):
            return False
        sentinel = policy.get("store_sentinel", DEFAULTS["store_sentinel"])
        if sentinel and not os.path.exists(os.path.join(p, sentinel)):
            return False
    return os.access(p, os.W_OK)


def _excl_set(policy: dict) -> set[str]:
    return {e.rstrip("/") for e in policy.get("exclude", DEFAULTS["exclude"])}


def _manifest(root: Path, excl: set[str]) -> dict[str, str]:
    m: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in excl]
        for f in filenames:
            p = Path(dirpath) / f
            try:
                rel = str(p.relative_to(root))
                m[rel] = "L:" + os.readlink(p) if p.is_symlink() else \
                    hashlib.sha256(p.read_bytes()).hexdigest()
            except OSError:
                m[str(p.relative_to(root))] = "ERR"
    return m


def verify(src: Path, dst: Path, excl: set | None = None) -> bool:
    """True when *dst* has the same (non-excluded) content as *src*.

    ``excl`` defaults to the DEFAULTS excludes; callers should pass the live
    policy's exclude set so a per-policy ``exclude`` is honoured.
    """
    excl = _excl_set(DEFAULTS) if excl is None else excl
    a = _manifest(Path(src), excl)
    b = _manifest(Path(dst), excl)
    if set(a) != set(b):
        return False
    for rel, chk in a.items():
        if chk.startswith("L:"):
            if b[rel] != chk:
                return False
        elif b[rel] != chk:
            return False
    return True


def run_rsync(src: str, dst: str, policy: dict) -> int:
    args = ["rsync", "-aHAX"]
    for e in policy.get("exclude", DEFAULTS["exclude"]):
        args += ["--exclude", e]
    args += [f"{src.rstrip('/')}/", f"{dst.rstrip('/')}/"]
    try:
        return subprocess.run(args, capture_output=True, text=True,
                              timeout=7200).returncode
    except (OSError, subprocess.TimeoutExpired):
        return 1


def _ledger(entry: dict) -> None:
    try:
        p = Path(_expand("~/.hermes/bot")) / "disk_offload-ledger.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError:
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", default=str(Path.home() / ".hermes/bot/disk_offload.json"))
    ap.add_argument("--survey", default="",
                    help="survey REPORT input (default: policy survey_out)")
    ap.add_argument("--store", default="")
    ap.add_argument("--out", default=str(Path.home() / ".hermes/bot/disk_offload-plan.json"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-refresh", action="store_true",
                    help="do not regenerate the survey before selecting")
    ap.add_argument("--ignore-idle", action="store_true",
                    help="one-time override of the idle gate (logged; for relief)")
    args = ap.parse_args(argv)

    policy = dict(DEFAULTS)
    if args.policy and os.path.exists(_expand(args.policy)):
        try:
            policy.update(json.loads(Path(_expand(args.policy)).read_text()))
        except (OSError, ValueError):
            pass
    if args.store:
        policy["store_mount"] = args.store

    if not policy.get("enabled") or not policy.get("store_mount"):
        print("[offload] disabled (enabled=false or no store_mount); no action")
        return 0

    survey_path = _expand(args.survey or policy.get("survey_out", DEFAULTS["survey_out"]))
    if not args.no_refresh and not survey_fresh(
            survey_path, float(policy.get("survey_max_age_s", 86400))):
        if refresh_survey(policy, survey_path):
            print(f"[offload] refreshed survey {survey_path}")

    survey = {}
    if os.path.exists(survey_path):
        try:
            survey = json.loads(Path(survey_path).read_text())
        except (OSError, ValueError):
            survey = {}

    now = time.time()
    cands = select(survey, policy)
    now_ready = store_ready(policy["store_mount"], policy)
    planned, moved, refused = [], 0, []
    for c in cands:
        name = os.path.basename(c["path"].rstrip("/"))
        if is_protected_path(c["path"]):
            refused.append({"path": c["path"], "why": "offload_guard: protected"})
            continue
        ok, why = eligible(c["path"], policy, now=now)
        if not ok:
            if not args.ignore_idle:
                continue
            why = why + " (idle override)"
        planned.append({**c, "name": name, "why": why})

    apply_ = args.apply and not args.dry_run
    for item in planned:
        dst = dest_for(policy["store_mount"], policy["store_subdir"], item["name"])
        if not apply_:
            print(f"[offload] WOULD MOVE {item['path']} ({item['mb']}MB) -> {dst}")
            continue
        if not now_ready:
            print(f"[offload] store {policy['store_mount']} not writable; skipping")
            break
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        if run_rsync(item["path"], dst, policy) != 0:
            print(f"[offload] rsync failed for {item['path']}; skipped")
            continue
        if policy.get("verify", True) and not verify(item["path"], dst,
                                                      _excl_set(policy)):
            print(f"[offload] verify FAILED for {item['path']}; keeping local")
            continue
        try:
            subprocess.run(["rm", "-rf", item["path"]], check=True)
            os.symlink(dst, item["path"])
        except (OSError, subprocess.CalledProcessError) as exc:
            print(f"[offload] link failed for {item['path']}: {exc}")
            continue
        moved += 1
        _ledger({"ts": now, "actor": "disk-offload", "path": item["path"],
                 "store": dst, "mb": item["mb"]})

    plan = {"ts": int(now), "store": policy["store_mount"],
            "store_ready": now_ready, "applied": apply_,
            "planned": [i["path"] for i in planned],
            "refused": refused, "moved": moved}
    try:
        out = Path(_expand(args.out))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(plan, indent=1) + "\n")
    except OSError:
        pass
    verb = "moved" if apply_ else "would move"
    moved_n = moved if apply_ else len(planned)
    print(f"[offload] {verb} {moved_n} item(s) ({sum(i['mb'] for i in planned)}MB); "
          f"refused={len(refused)} plan={args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
