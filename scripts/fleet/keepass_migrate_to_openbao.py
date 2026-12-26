#!/usr/bin/env python3
"""keepass_migrate_to_openbao.py — migrate kdbx entries into the OpenBao authority.

PLAN-keepass-retirement, Phase 2. Reads fields from the source kdbx (per the
inventory), routes each entry, and merges it into the destination KV set. Values
are never printed. Idempotent: entries already present in a destination are left
untouched.

Routing:
  SSH (title contains "ssh")                      -> secret/fleet/ssh     .entries
  nostr/nsite/npub/ngit/bunker/relay              -> secret/fleet/nostr   .entries
  everything else                                 -> secret/fleet/keepass .entries
The `.vault-master` value is stored in secret/fleet/keepass.vault_master.

Usage:
  keepass_migrate_to_openbao.py --inventory /tmp/keepass-inventory.json [--apply]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HOME = Path.home()
CLI = os.environ.get("KEEPASSXC_CLI", "keepassxc-cli")
SOPS = os.environ.get("SOPS_BIN", "/usr/local/bin/sops")
ADDR = os.environ.get("BAO_ADDR", "http://[fd00:db8::1]:8200")

# Prefer the richest / most recent source db per title.
DB_PREF = ["keepass-retired-20261001T082928Z/openrouter.kdbx",
           "secrets/secrets.kdbx",
           "keepass-retired-20261001T082928Z/openrouter-2026-09-27-for-operator.kdbx"]


def _sops_get(path: Path, field: str) -> str:
    key = HOME / ".hermes/keys/fleet-age.key"
    if not key.is_file():
        key = HOME / ".hermes/secrets/age.key"
    env = dict(os.environ, SOPS_AGE_KEY_FILE=str(key))
    out = subprocess.run([SOPS, "-d", str(path)], env=env,
                         capture_output=True, text=True, timeout=60, check=True).stdout
    import yaml  # noqa: PLC0415
    return (yaml.safe_load(out) or {}).get(field, "")


def _api(method: str, path: str, token: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ADDR.rstrip("/") + path, data=data, method=method)
    req.add_header("X-Vault-Token", token)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310
            raw = r.read().decode()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:  # noqa: F821
        if e.code == 404:
            return {}
        raise


def _entries(data: dict) -> dict:
    e = data.get("entries", {})
    if isinstance(e, str):
        try:
            return json.loads(e)
        except ValueError:
            return {}
    return e if isinstance(e, dict) else {}


def route(title: str) -> str:
    t = title.lower()
    if "ssh" in t:
        return "ssh"
    if any(k in t for k in ("nostr", "nsite", "npub", "ngit", "bunker", "relay key")):
        return "nostr"
    return "keepass"


def fields(db: Path, master: str, entry: str) -> dict:
    out = {}
    for attr, key in (("UserName", "username"), ("Password", "password"),
                      ("URL", "url"), ("Notes", "notes")):
        try:
            r = subprocess.run([CLI, "show", "-q", "-a", attr, str(db), entry],
                               input=f"{master}\n", capture_output=True, text=True,
                               timeout=30)
        except (subprocess.TimeoutExpired, OSError):
            r = None
        out[key] = r.stdout.strip() if (r and r.returncode == 0) else ""
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--inventory", default="/tmp/keepass-inventory.json")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)

    inv = json.loads(Path(args.inventory).read_text())
    repo = HOME / "hermes-orchestration"
    token = _sops_get(repo / "state/sops/secrets.enc.yaml", "root_token")
    masters = {"keepass_master": _sops_get(repo / "state/sops/env-master.enc.yaml", "keepass_master"),
               "vault_master": (HOME / "secrets/.vault-master").read_text().strip()}

    # map title -> (db, master_label), highest-priority source first
    source: dict[str, tuple[str, str]] = {}
    order: list[str] = []
    for pref in DB_PREF:
        for dbpath in inv["sources"]:
            if pref in dbpath and dbpath not in order:
                order.append(dbpath)
    for dbpath in inv["sources"]:
        if dbpath not in order:
            order.append(dbpath)
    for dbpath in order:
        info = inv["sources"][dbpath]
        if info["master"] == "locked":
            continue
        for title in info["titles"]:
            source.setdefault(title, (dbpath, info["master"]))

    def _data(resp: dict) -> dict:
        return resp.get("data", {}).get("data", {}) if isinstance(resp, dict) else {}

    dests = {name: _entries(_data(_api("GET", f"/v1/secret/data/fleet/{name}", token)))
             for name in ("keepass", "nostr", "ssh")}
    vault_master_seen = False
    added = {name: 0 for name in dests}

    for title, (dbpath, mlab) in sorted(source.items()):
        d = Path(dbpath)
        if not d.is_absolute():
            d = HOME / dbpath
        if title == "Vault master (secrets.kdbx)":
            vault_master_seen = True
            continue  # handled via .vault-master field below
        target = route(title)
        if title in dests[target]:
            continue
        dests[target][title] = fields(d, masters.get(mlab, ""), title)
        added[target] += 1
        print(f"  [{target}] + {title}")

    print(f"added: {added}")
    if not args.apply:
        print("(dry-run; pass --apply to write)")
        return 0

    for name, entries in dests.items():
        cur = _data(_api("GET", f"/v1/secret/data/fleet/{name}", token))
        if not entries and name != "keepass":
            continue
        data = dict(cur)  # preserve existing fields (nostr relays/signer, keepass roots)
        data["entries"] = json.dumps(entries, ensure_ascii=False)
        if name == "keepass" and (vault_master_seen or (HOME / "secrets/.vault-master").is_file()):
            data["vault_master"] = masters["vault_master"]
        _api("POST", f"/v1/secret/data/fleet/{name}", token, {"data": data})
        print(f"wrote secret/fleet/{name} ({len(entries)} entries)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
