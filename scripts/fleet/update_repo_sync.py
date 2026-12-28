#!/usr/bin/env python3
"""update_repo_sync.py — feed public board repos into fleet_repo_sync.json (D-126).

Merges the fleet map's `repos.json` (board -> public repo URL) into this node's
`~/.hermes/bot/fleet_repo_sync.json` so `fleet_repo_sync.py` can clone them into
`~/repos/<board>`, making `repo:<board>` resolvable for offload.

Existing entries are preserved. Default is active-first (boards with ready/todo
work); pass --all for every public board.

Usage: update_repo_sync.py [--all] [--map-dir DIR] [--print]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOT = HERMES / "bot"
SYNC = BOT / "fleet_repo_sync.json"
DEFAULT_MAP = BOT / "fleet_map"


def _read(p, d):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return d


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--map-dir", default=str(DEFAULT_MAP))
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--print", action="store_true")
    args = ap.parse_args(argv)
    map_dir = Path(args.map_dir)

    repos_map = _read(map_dir / "repos.json", {}) or {}
    public = _read(map_dir / "public_boards.json", {}) or {}
    if not repos_map:
        print("update_repo_sync: no repos.json in map dir (run classifier)")
        return 1

    if not args.all:
        repos_map = {s: u for s, u in repos_map.items()
                     if (public.get(s, {}).get("ready", 0)
                         + public.get(s, {}).get("todo", 0)) > 0}

    cfg = _read(SYNC, {}) or {}
    cfg.setdefault("repos", {})
    cfg.setdefault("update_existing", True)
    before = len(cfg["repos"])
    added = 0
    for slug, url in repos_map.items():
        if slug not in cfg["repos"]:
            cfg["repos"][slug] = url
            added += 1

    if args.print:
        print(json.dumps({"added": added, "total": len(cfg["repos"]),
                          "entries": sorted(repos_map)}, indent=1))
        return 0

    tmp = SYNC.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=1))
    tmp.replace(SYNC)
    print(f"update_repo_sync: +{added} (was {before}, now {len(cfg['repos'])}); "
          f"targets={sorted(repos_map)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
