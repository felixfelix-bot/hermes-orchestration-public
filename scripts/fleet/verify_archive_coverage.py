#!/usr/bin/env python3
"""Verify every stranded branch from the inventory has an archive/* tag."""
import glob
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.expanduser("~/worktrees/hc-series/scripts/fleet"))
import repo_consolidate as rc  # noqa: E402


def archive_tags(owner, repo):
    out = subprocess.run(
        ["gh", "api", "--paginate", "-q", ".[].ref",
         f"repos/{owner}/{repo}/git/matching-refs/tags/archive/"],
        capture_output=True, text=True)
    return [l for l in out.stdout.splitlines() if l.strip()]


def main():
    inv_path = sorted(glob.glob(os.path.expanduser("~/reports/rc-inventory2-*.json")))[-1]
    data = json.load(open(inv_path))
    cfg = rc.load_config()
    repos_cfg = cfg.get("repos", {})
    gaps = []
    total_want = total_have = 0
    for key, rec in data["repos"].items():
        if "error" in rec:
            print(f"{key}: SKIP (inventory error)")
            continue
        rc_cfg = repos_cfg.get(key, {})
        if rc_cfg.get("mode") in ("external", "exclude") or rc_cfg.get("exclude"):
            continue
        owner = rc_cfg.get("owner", cfg.get("owner", "example-user"))
        repo = rc_cfg.get("repo", key)
        stranded = [r["branch"] for r in rec.get("stranded", [])]
        tags = archive_tags(owner, repo)
        have = len(tags)
        want = len(stranded)
        total_want += want
        total_have += have
        status = "OK" if have >= want else "GAP"
        if status == "GAP":
            tagged = set(t.split("/")[-1] for t in tags)
            miss = [b for b in stranded if b.replace("/", "-") not in tagged]
            gaps.append((key, miss))
        print(f"{key}: stranded={want} archive_tags={have} {status}", flush=True)
    print(f"\nTOTAL stranded={total_want} archive_tags={total_have}")
    if gaps:
        print("GAPS:")
        for k, miss in gaps:
            print(f"  {k}: {len(miss)} missing -> {miss[:8]}")
    else:
        print("No coverage gaps.")


if __name__ == "__main__":
    main()
