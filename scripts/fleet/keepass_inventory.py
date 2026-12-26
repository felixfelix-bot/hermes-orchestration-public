#!/usr/bin/env python3
"""keepass_inventory.py — enumerate kdbx entry *titles* into a manifest.

PLAN-keepass-retirement, Phase 1. Values are NEVER read or printed: only entry
titles (paths) so a migration manifest can be built and gaps found.

It tries the two known masters against every candidate database and records
which one opens it (or `locked` if neither). Masters are taken from the
authority (sops `env-master.keepass_master`) and `~/.hermes`/`~/secrets`
(`.vault-master`), or overridden with files.

Usage:
  keepass_inventory.py --out /tmp/keepass-inventory.json
  keepass_inventory.py --json
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
from pathlib import Path

HOME = Path.home()
CLI = os.environ.get("KEEPASSXC_CLI", "keepassxc-cli")
SOPS = os.environ.get("SOPS_BIN", "/usr/local/bin/sops")


def _keepass_master() -> str | None:
    """Read keepass_master from the sops authority (never printed)."""
    repo = HOME / "hermes-orchestration"
    key = HOME / ".hermes/keys/fleet-age.key"
    if not key.is_file():
        key = HOME / ".hermes/secrets/age.key"
    env = dict(os.environ, SOPS_AGE_KEY_FILE=str(key))
    try:
        out = subprocess.run(
            [SOPS, "-d", str(repo / "state/sops/env-master.enc.yaml")],
            env=env, capture_output=True, text=True, timeout=60, check=True).stdout
        import yaml  # noqa: PLC0415
        return (yaml.safe_load(out) or {}).get("keepass_master")
    except Exception:
        return None


def _vault_master() -> str | None:
    p = HOME / "secrets/.vault-master"
    if p.is_file():
        return p.read_text().strip()
    return None


def _titles(db: Path, master: str, timeout: int = 30) -> list[str] | None:
    try:
        r = subprocess.run([CLI, "ls", "-R", "-q", str(db)],
                           input=f"{master}\n", capture_output=True,
                           text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    if r.returncode != 0:
        return None
    titles = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    titles = [t for t in titles if t not in ("Recycle Bin/",)]
    return titles


def find_dbs() -> list[Path]:
    seen: set[Path] = set()
    out: list[Path] = []
    for pat in ("secrets/**/*.kdbx", "secrets/*.kdbx",
                "secrets/**/*.kdbx.*", "secrets/*.kdbx.*"):
        for p in glob.glob(str(HOME / pat), recursive=True):
            pp = Path(p)
            if pp.is_file() and pp not in seen:
                seen.add(pp)
                out.append(pp)
    return sorted(out)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Inventory kdbx entry titles")
    ap.add_argument("--out", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--keepass-master-file", default=None)
    ap.add_argument("--vault-master-file", default=None)
    args = ap.parse_args(argv)

    km = (Path(args.keepass_master_file).read_text().strip()
          if args.keepass_master_file else None) or _keepass_master()
    vm = (Path(args.vault_master_file).read_text().strip()
          if args.vault_master_file else None) or _vault_master()

    masters = [("keepass_master", km), ("vault_master", vm)]
    result: dict = {"sources": {}, "all_titles": []}
    all_titles: set[str] = set()

    for db in find_dbs():
        rel = str(db.relative_to(HOME))
        opened = None
        for label, pw in masters:
            if not pw:
                continue
            titles = _titles(db, pw)
            if titles is not None:
                opened = {"master": label, "titles": titles}
                break
        if opened:
            result["sources"][rel] = opened
            all_titles.update(opened["titles"])
            print(f"  {rel}: {len(opened['titles'])} entries (master={opened['master']})")
        else:
            result["sources"][rel] = {"master": "locked", "titles": []}
            print(f"  {rel}: LOCKED (unknown master)")

    result["all_titles"] = sorted(all_titles)
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=2) + "\n")
        print(f"wrote {args.out}")
    if args.json:
        print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
