#!/usr/bin/env python3
"""worktree_orphan_audit.py — inventory and quarantine orphaned worktree dirs.

The worktree reaper only handles *registered* linked worktrees. Everything else
under ``~/worktrees`` (plain clones, broken ``.git`` files, loose directories)
accumulates forever. This audit classifies every entry and quarantines the safe
orphans; it never deletes a registered worktree with unique work.

Kinds:
  registered  link to a live gitdir and git resolves it
  broken      a ``.git`` file whose gitdir target is gone / unusable
  plain-clone a directory with its own ``.git`` directory
  non-git     no ``.git`` at all

Decisions:
  keep        registered, clean, merged, not in use
  review      dirty, unique commits, in use, or too young to touch
  quarantine  orphan (broken/plain-clone/non-git) older than the age threshold

Quarantine = tar.gz + manifest line + sha256, verified **before** the source is
removed. Default is a report; ``--apply`` performs the quarantine.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PAID_KINDS = ("broken", "plain-clone", "non-git")


def _run(argv: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(argv, 1, "", "")


def _dir_size(path: Path) -> int:
    p = _run(["du", "-sb", str(path)], timeout=60)
    if p.returncode == 0 and p.stdout:
        try:
            return int(p.stdout.split()[0])
        except (ValueError, IndexError):
            pass
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _cwds() -> set[str]:
    out: set[str] = set()
    for pp in Path("/proc").glob("[0-9]*"):
        try:
            out.add(os.path.realpath(str((pp / "cwd").resolve())))
        except OSError:
            continue
    return out


def _in_use(path: Path, cwds: set[str]) -> bool:
    real = os.path.realpath(str(path))
    for c in cwds:
        if c == real or c.startswith(real + os.sep):
            return True
    return False


def _git_facts(path: Path) -> dict:
    """Return kind + git facts for one directory (no size, no age)."""
    dot = path / ".git"
    if dot.is_dir():
        kind = "plain-clone"
    elif dot.is_file():
        target = ""
        try:
            for line in dot.read_text().splitlines():
                if line.startswith("gitdir:"):
                    target = line.split(":", 1)[1].strip()
                    break
        except OSError:
            target = ""
        resolved = (path / target).resolve() if target else None
        kind = "registered" if resolved and resolved.exists() else "broken"
    else:
        kind = "non-git"

    facts = {"kind": kind, "dirty": 0, "unique": 0, "base": ""}
    if kind == "non-git":
        return facts
    p = _run(["git", "-C", str(path), "rev-parse", "--git-dir"])
    if p.returncode != 0:
        facts["kind"] = "broken"
        return facts
    st = _run(["git", "-C", str(path), "status", "--porcelain",
               "--untracked-files=no"])
    facts["dirty"] = len([ln for ln in st.stdout.splitlines()
                          if "node_modules/" not in ln])
    base = _run(["git", "-C", str(path), "symbolic-ref", "--short",
                 "refs/remotes/origin/HEAD"])
    base_name = base.stdout.strip().removeprefix("origin/") or "master"
    facts["base"] = base_name
    if _run(["git", "-C", str(path), "rev-parse", "--verify", "-q",
             base_name]).returncode == 0:
        anc = _run(["git", "-C", str(path), "merge-base", "--is-ancestor",
                    "HEAD", base_name])
        if anc.returncode != 0:
            cnt = _run(["git", "-C", str(path), "rev-list", "--count",
                        f"{base_name}..HEAD"])
            try:
                facts["unique"] = int(cnt.stdout.strip() or 0)
            except ValueError:
                facts["unique"] = 0
    return facts


def decide(kind: str, *, age_days: float, dirty: int, unique: int,
           in_use: bool, orphan_max_age_days: float) -> str:
    if in_use or dirty > 0 or unique > 0:
        return "review"
    if kind in PAID_KINDS:
        return "quarantine" if age_days >= orphan_max_age_days else "review"
    return "keep"


def audit(root: Path, *, orphan_max_age_days: float = 14.0,
          now: float | None = None, cwds: set[str] | None = None,
          with_size: bool = True) -> list[dict]:
    now = time.time() if now is None else now
    cwds = _cwds() if cwds is None else cwds
    entries: list[dict] = []
    if not root.is_dir():
        return entries
    for path in sorted(root.iterdir()):
        if path.name.startswith(".") or path.is_symlink() or not path.is_dir():
            continue
        try:
            age_days = max(0.0, (now - path.stat().st_mtime) / 86400)
        except OSError:
            continue
        facts = _git_facts(path)
        used = _in_use(path, cwds)
        decision = decide(facts["kind"], age_days=age_days, dirty=facts["dirty"],
                          unique=facts["unique"], in_use=used,
                          orphan_max_age_days=orphan_max_age_days)
        entries.append({
            "name": path.name,
            "path": str(path),
            "kind": facts["kind"],
            "decision": decision,
            "age_days": round(age_days, 1),
            "dirty": facts["dirty"],
            "unique": facts["unique"],
            "base": facts["base"],
            "in_use": used,
            "size_bytes": _dir_size(path) if with_size else 0,
        })
    return entries


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def quarantine(entry: dict, quarantine_dir: Path) -> dict:
    """Tar one orphan, verify it, then remove the source. Returns the artifact."""
    src = Path(entry["path"])
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    tar = quarantine_dir / f"{entry['name']}-{ts}.tar.gz"
    p = _run(["tar", "-czf", str(tar), "-C", str(src.parent), src.name],
             timeout=1800)
    if p.returncode != 0:
        tar.unlink(missing_ok=True)
        raise RuntimeError(f"tar failed for {src}: {p.stderr.strip()[:200]}")
    verify = _run(["tar", "-tzf", str(tar)], timeout=1800)
    if verify.returncode != 0:
        raise RuntimeError(f"tar verify failed for {src}")
    art = {"ts": ts, "name": entry["name"], "kind": entry["kind"],
           "tar": str(tar), "bytes": tar.stat().st_size,
           "sha256": _sha256(tar), "size_bytes": entry.get("size_bytes", 0)}
    with open(quarantine_dir / "manifest.jsonl", "a") as fh:
        fh.write(json.dumps(art) + "\n")
    shutil.rmtree(src)
    return art


def _load_budget(path: Path | None) -> dict:
    if not path:
        return {}
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def main(argv: list[str]) -> int:
    root_default = Path.home() / "worktrees"
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=str(root_default))
    ap.add_argument("--orphan-max-age-days", type=float, default=None)
    ap.add_argument("--budget", default=None,
                    help="disk_budget.json (default: repo state/fleet/disk_budget.json)")
    ap.add_argument("--quarantine-dir",
                    default=str(Path.home() / ".hermes/quarantine/worktrees"))
    ap.add_argument("--apply", action="store_true",
                    help="quarantine the safe orphans (default: report only)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-size", action="store_true")
    args = ap.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[2]
    budget_path = Path(args.budget) if args.budget else \
        repo_root / "state" / "fleet" / "disk_budget.json"
    budget = _load_budget(budget_path)
    age = args.orphan_max_age_days
    if age is None:
        age = float(budget.get("orphan_max_age_days", 14))
    max_gb = float(budget.get("worktrees_max_gb", 0) or 0)

    root = Path(os.path.expanduser(args.root))
    entries = audit(root, orphan_max_age_days=age, with_size=not args.no_size)
    total = sum(e["size_bytes"] for e in entries)
    over = max_gb > 0 and total > max_gb * (1 << 30)
    counts: dict[str, int] = {}
    for e in entries:
        counts[e["decision"]] = counts.get(e["decision"], 0) + 1

    applied: list[dict] = []
    if args.apply:
        for e in entries:
            if e["decision"] != "quarantine":
                continue
            try:
                applied.append(quarantine(e, Path(args.quarantine_dir)))
                e["decision"] = "quarantined"
            except (OSError, RuntimeError) as exc:
                e["decision"] = "error"
                e["error"] = str(exc)

    report = {"ts": datetime.now(timezone.utc).isoformat(), "root": str(root),
              "orphan_max_age_days": age, "total_bytes": total,
              "total_gb": round(total / (1 << 30), 2),
              "worktrees_max_gb": max_gb, "over_budget": over,
              "counts": counts, "applied": applied, "entries": entries}
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"worktree-orphan-audit: {root} entries={len(entries)} "
          f"total={report['total_gb']}GB" +
          (f" OVER budget {max_gb}GB" if over else ""))
    print(" ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    for e in entries:
        if e["decision"] == "keep":
            continue
        extra = f" dirty={e['dirty']} unique={e['unique']}" if e["kind"] != "non-git" else ""
        print(f"  {e['decision']:<11} {e['kind']:<11} {e['age_days']:>6.1f}d "
              f"{e['name']}{extra}")
        if e.get("error"):
            print(f"    error: {e['error']}")
    if applied:
        print(f"quarantined {len(applied)} -> {args.quarantine_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
