#!/usr/bin/env python3
"""Consolidate CI-side using the precomputed inventory (avoids per-branch API
compares). For each resolvable in-scope repo, merge its ahead_clean branches
into the default branch (test-gated) and push; diverged branches are left for a
human (surface)."""
import glob
import json
import os
import sys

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
        default = rec["default"]
        clean = [r["branch"] for r in rec.get("stranded", [])
                 if r["kind"] == "ahead_clean"]
        if not clean:
            print(f"{key}: nothing clean", flush=True)
            continue
        try:
            res = rc.ci_land(owner, repo, default, clean)
            print(f"{key}: merged={len(res['merged'])} conflict={len(res['conflicts'])} "
                  f"tests={res['tests']} pushed={res['pushed']}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"{key}: ERROR {type(e).__name__}: {e}", flush=True)


if __name__ == "__main__":
    main()
