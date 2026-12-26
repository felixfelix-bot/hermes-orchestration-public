#!/usr/bin/env python3
"""fleet_fit_build.py — generate this node's fleet_fit.json (K.0).

Surveys locally-present repos + toolchains and writes a fit profile used by the
router to decide which fleet tasks this node is suited for. Role-aware defaults:
a canary node prefers light/experimental work and excludes nothing; a stable
node prefers heavy work and excludes canary-only tasks.

Usage: fleet_fit_build.py [--print]
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
OUT = BOT / "fleet_fit.json"
DISK_POLICY = BOT / "disk_policy.json"
REPOS = Path.home() / "repos"

# marker file -> language tag
_MARKERS = {
    "go.mod": "go", "Cargo.toml": "rust", "package.json": "ts",
    "pyproject.toml": "python", "requirements.txt": "python",
    "platformio.ini": "c", "CMakeLists.txt": "c", "Makefile": "c",
    "bun.lockb": "ts", "bun.lock": "ts", "tsconfig.json": "ts",
}


def _languages(repo: Path) -> set[str]:
    langs = set()
    for marker, lang in _MARKERS.items():
        if (repo / marker).exists():
            langs.add(lang)
    return langs


def _is_materialized(repo: Path) -> bool:
    """True only if `repo` has a real checkout (>=1 commit).

    2026-10-09 (O3): `materialize_private_boards` leaves a HOLLOW .git (no
    commits, no origin) when the authenticated clone fails. Counting that made a
    node advertise repos it cannot work in, so the fleet routed work to a hollow
    peer (workers then ran against an empty tree). Require a resolvable HEAD.
    """
    if not (repo / ".git").exists():
        return False
    try:
        r = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "-q", "HEAD"],
            capture_output=True, timeout=10)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def build() -> dict:
    cfg = {}
    try:
        cfg = json.loads((BOT / "fleet.json").read_text())
    except Exception:
        pass
    role = cfg.get("role", "worker")
    node = cfg.get("node") or socket.gethostname()

    repos = []
    langs: set[str] = set()
    skipped_hollow = 0
    if REPOS.is_dir():
        for d in sorted(REPOS.iterdir()):
            if not d.is_dir() or d.name.startswith("."):
                continue
            if not _is_materialized(d):
                skipped_hollow += 1
                continue
            repos.append(d.name)
            langs |= _languages(d)

    caps = ["local-keys"]
    exclusions: list[str] = []
    prefer = ["medium"]
    prof_root = Path.home() / ".hermes" / "profiles"
    if role == "stable":
        prefer = ["heavy", "medium"]
        exclusions = ["canary-only"]
        worker_profile = "worker-node-b" if (prof_root / "worker-node-b").exists() else "worker-base"
    else:  # canary
        caps.append("canary")
        prefer = ["light", "medium"]
        worker_profile = "worker-base"

    # Phase V6.2 — disk fit + per-node disk policy (reserve set from measured data;
    # deployed to bot/disk_policy.json by role 18, overridable by env).
    try:
        free_gb = round(shutil.disk_usage(str(Path.home())).free / 1e9, 1)
    except Exception:
        free_gb = 0.0
    pol = {}
    try:
        pol = json.loads(DISK_POLICY.read_text())
    except Exception:
        pol = {}
    reserve_gb = float(pol.get("reserve_gb", os.environ.get("FLEET_DISK_RESERVE_GB", 10)))
    if pol.get("prefer_classes"):
        prefer = list(pol["prefer_classes"])

    return {
        "node": node,
        "role": role,
        "repos": repos[:400],
        "languages": sorted(langs) or ["python", "ts", "go", "c", "rust"],
        "capabilities": caps,
        "exclusions": exclusions,
        "prefer_classes": prefer,
        "max_class": "heavy",
        "worker_profile": worker_profile,
        "disk_free_gb": free_gb,
        "disk_reserve_gb": reserve_gb,
        "max_disk_gb": round(max(0.0, free_gb - reserve_gb), 1),
        "skipped_hollow_repos": skipped_hollow,
        "ts": int(__import__("time").time()),
    }


def main(argv: list[str]) -> int:
    fit = build()
    if "--print" in argv:
        print(json.dumps(fit, indent=1))
        return 0
    BOT.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(fit, indent=1))
    tmp.replace(OUT)
    print(f"fleet_fit.json: {fit['node']} ({fit['role']}) "
          f"repos={len(fit['repos'])} langs={fit['languages']} "
          f"caps={fit['capabilities']} excl={fit['exclusions']} "
          f"skipped_hollow={fit['skipped_hollow_repos']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
