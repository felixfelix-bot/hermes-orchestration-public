#!/usr/bin/env python3
"""Archive every stranded branch tip under refs/tags/archive/<branch> using the
precomputed inventory. Guarantees all commit hashes stay checkoutable after any
later delete / rebase / force-push."""
import glob
import json
import os
import sys
import time

sys.path.insert(0, os.path.expanduser("~/worktrees/hc-series/scripts/fleet"))
import repo_consolidate as rc  # noqa: E402


def main():
    inv_path = sorted(glob.glob(os.path.expanduser("~/reports/rc-inventory2-*.json")))[-1]
    inv = json.load(open(inv_path))
    cfg = rc.load_config()
    repos_cfg = cfg.get("repos", {})
    only = set(a for a in sys.argv[1:] if a)
    for key, rec in inv["repos"].items():
        if "error" in rec:
            continue
        if only and key not in only:
            continue
        rc_cfg = repos_cfg.get(key, {})
        if rc_cfg.get("mode") in ("external", "exclude") or rc_cfg.get("exclude"):
            continue
        owner = rc_cfg.get("owner", cfg.get("owner", "example-user"))
        repo = rc_cfg.get("repo", key)
        n = 0
        for r in rec.get("stranded", []):
            if rc.archive_tag(owner, repo, r["branch"]):
                n += 1
            time.sleep(0.4)
        print(f"{key}: archived {n}/{len(rec.get('stranded', []))}", flush=True)


if __name__ == "__main__":
    main()
