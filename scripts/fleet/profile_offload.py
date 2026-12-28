#!/usr/bin/env python3
"""profile_offload.py — Phase B: offload INACTIVE hermes worker profiles.

Worker profiles under ``~/.hermes/profiles/<name>`` are large (state.db, skills,
sessions) and, once a worker stops being dispatched, never shrink. This moves the
*inactive* ones to the external store (rsync + sha256 verify + symlink), so a
later dispatch still resolves the profile through the symlink when the store is
mounted.

Reviewed-safe class (extends offload_guard.py — ``.hermes`` stays protected for
everything EXCEPT an explicitly-named inactive profile):

  * KEEP if the profile is the ``manager`` (or otherwise protected by name), has a
    live process cwd inside it, or was touched within ``idle_days``.
  * Only ever moves ``~/.hermes/profiles/<name>`` (never the profile root, never
    ``.hermes`` itself).
  * Fails closed if the store is not a real mount with its sentinel.
  * Dry-run by default; ``--apply`` performs the move.

Usage:
  profile_offload.py [--policy ~/.hermes/bot/profile_offload.json] [--apply]
"""
from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import os
import shutil
import sys
import time
from pathlib import Path

_FLEET = Path(__file__).resolve().parent


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _FLEET / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_guard = _load("offload_guard")
_disk = _load("disk_offload")

DEFAULTS = {
    "enabled": False,
    "store_mount": "",
    "store_subdir": "cw-offload/profiles",
    "store_sentinel": ".cw-store",
    "require_mount": True,
    "idle_days": 14,
    "min_size_mb": 50,
    "protected": ["manager"],
}


def _expand(p: str) -> str:
    return os.path.expanduser(os.path.expandvars(p))


def _dir_size(path: Path) -> int:
    total = 0
    for dp, dns, fns in os.walk(path):
        if Path(dp).is_symlink():
            dns[:] = []
            continue
        for f in fns:
            try:
                total += os.path.getsize(os.path.join(dp, f))
            except OSError:
                continue
    return total


def load_policy(path: str) -> dict:
    pol = dict(DEFAULTS)
    try:
        pol.update(json.loads(Path(_expand(path)).read_text()))
    except (OSError, ValueError):
        pass
    return pol


def profile_safe(name: str, mtime: float, now: float, idle_days: float,
                 active_cwds: set, protected) -> tuple[bool, str]:
    """Pure: is this profile safe to offload?"""
    if name in set(protected):
        return False, "protected"
    if name in set(active_cwds):
        return False, "active-cwd"
    idle = (now - mtime) / 86400.0
    if idle < float(idle_days):
        return False, f"idle={idle:.1f}d<{idle_days}d"
    return True, f"idle={idle:.1f}d"


def active_profile_cwds(profiles_root: Path) -> set:
    """Names of profiles with a live process cwd inside them."""
    root = str(profiles_root)
    out = set()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            cwd = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            continue
        if cwd.startswith(root + "/"):
            out.add(cwd[len(root) + 1:].split("/")[0])
    return out


def activity_mtime(profile_dir: Path) -> float:
    """Last real activity: the profile state.db mtime (falls back to dir mtime).

    The profile DIRECTORY mtime is churned daily by config/profile sync, so it
    is not an idleness signal; the state DB only moves when the worker runs.
    """
    for rel in ("state.db", "state/state.db"):
        try:
            return (profile_dir / rel).stat().st_mtime
        except OSError:
            pass
    try:
        return profile_dir.stat().st_mtime
    except OSError:
        return 0.0


def select(profiles_root: Path, policy: dict, now: float,
           active_cwds: set) -> list[dict]:
    out = []
    if not profiles_root.is_dir():
        return out
    min_mb = int(policy.get("min_size_mb", 50))
    for d in sorted(profiles_root.iterdir()):
        if not d.is_dir() or d.is_symlink():
            continue
        try:
            mtime = activity_mtime(d)
        except OSError:
            continue
        ok, why = profile_safe(d.name, mtime, now, policy.get("idle_days", 30),
                               active_cwds, policy.get("protected", []))
        if not ok:
            continue
        mb = _dir_size(d) // 1_000_000
        if mb < min_mb:
            continue
        out.append({"name": d.name, "path": str(d), "mb": mb, "why": why})
    out.sort(key=lambda x: -x["mb"])
    return out


def offload_one(item: dict, policy: dict, applied: bool) -> str:
    name, path = item["name"], item["path"]
    if _guard.is_protected(path, allow_profile=name):
        return "guard-refused"
    dest = _disk.dest_for(policy["store_mount"], policy["store_subdir"], name)
    if not applied:
        return f"WOULD MOVE {path} ({item['mb']}MB) -> {dest}"
    if not _disk.store_ready(policy["store_mount"], policy):
        return "store-not-ready"
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    if _disk.run_rsync(path, dest, policy) != 0:
        return "rsync-failed"
    if policy.get("verify", True) and not _disk.verify(Path(path), Path(dest),
                                                       _disk._excl_set(policy)):
        return "verify-failed"
    try:
        shutil.rmtree(path)
        os.symlink(dest, path)
    except OSError as exc:
        return f"link-failed: {exc}"
    return f"moved -> {dest}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", default=str(Path.home() / ".hermes/bot/profile_offload.json"))
    ap.add_argument("--profiles-root", default="~/.hermes/profiles")
    ap.add_argument("--out", default=str(Path.home() / ".hermes/bot/profile_offload-plan.json"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    policy = load_policy(args.policy)
    if not policy.get("enabled") or not policy.get("store_mount"):
        print("[profiles] disabled (enabled=false or no store_mount); no action")
        return 0

    now = time.time()
    root = Path(_expand(args.profiles_root))
    cwds = active_profile_cwds(root)
    items = select(root, policy, now, cwds)
    apply_ = args.apply and not args.dry_run
    results = []
    for it in items:
        r = offload_one(it, policy, apply_)
        results.append({"name": it["name"], "result": r})
        print(f"[profiles] {r}")

    plan = {"ts": int(now), "applied": apply_, "candidates": len(items),
            "moved": sum(1 for r in results if r["result"].startswith("moved")),
            "results": results}
    try:
        out = Path(_expand(args.out))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(plan, indent=1) + "\n")
    except OSError:
        pass
    verb = "moved" if apply_ else "would move"
    n = plan["moved"] if apply_ else len(items)
    print(f"[profiles] {verb} {n} profile(s); plan={args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
