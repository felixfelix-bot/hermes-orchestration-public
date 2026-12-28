#!/usr/bin/env python3
"""Clear stale Roo Code provider profiles so a clean import can replace them.

Roo Code stores its provider profiles in VS Code SecretStorage
(`roo_cline_config_api_config`) plus light metadata in global state. Import
merges profiles but cannot delete them, so this script removes the stored set:

  1. refuses to run while VS Code is open (SQLite would be mid-write),
  2. backs up state.vscdb,
  3. deletes the Roo profile secret,
  4. clears listApiConfigMeta / currentApiConfigName and the active-profile
     fields, leaving tasks, custom modes, prompts and approvals untouched.

Afterwards, open VS Code and run "Roo Code: Import Settings" with the file from
`roo_code_profiles.py`. If the profile list is still populated, VS Code kept a
copy in the OS keyring: delete the profiles in Roo's UI instead (nothing here is
destructive beyond the profile list).

Usage:
    scripts/fleet/roo_code_prune_profiles.py --dry-run
    scripts/fleet/roo_code_prune_profiles.py
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import time

DEFAULT_DB = pathlib.Path.home() / ".config/Code/User/globalStorage/state.vscdb"
ROO_STATE_KEY = "RooVeterinaryInc.roo-cline"
ROO_SECRET_KEY = "roo_cline_config_api_config"
SECRET_PREFIX = "secret://"
ACTIVE_PROFILE_FIELDS = (
    "apiProvider",
    "openAiBaseUrl",
    "openAiModelId",
    "openAiCustomModelInfo",
    "openAiHeaders",
    "openAiLegacyFormat",
    "openAiR1FormatEnabled",
)


def die(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"error: {msg}", file=sys.stderr)
    raise SystemExit(1)


def vscode_running() -> list[str]:
    found = []
    for name in ("code", "code-insiders", "codium"):
        try:
            r = subprocess.run(["pgrep", "-x", name], capture_output=True, text=True)
        except FileNotFoundError:
            continue
        pids = [p for p in r.stdout.split() if p]
        if pids:
            found.append(f"{name} (pid {', '.join(pids)})")
    return found


def roo_secret_rows(con: sqlite3.Connection) -> list[str]:
    rows = con.execute(
        "select key from ItemTable where key like ? and key like ? and key like ?",
        (f"{SECRET_PREFIX}%", "%rooveterinaryinc.roo-cline%", f"%{ROO_SECRET_KEY}%"),
    ).fetchall()
    return [r[0] for r in rows]


def load_roo_state(con: sqlite3.Connection) -> tuple[str, dict | None]:
    row = con.execute("select value from ItemTable where key=?", (ROO_STATE_KEY,)).fetchone()
    if not row:
        return "", None
    raw = row[0]
    try:
        return raw, json.loads(raw)
    except json.JSONDecodeError:
        die(f"{ROO_STATE_KEY} is not valid JSON; refusing to rewrite it")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=str(DEFAULT_DB), help="VS Code state.vscdb")
    ap.add_argument("--dry-run", action="store_true", help="report only")
    ap.add_argument("--allow-running", action="store_true", help="skip the VS Code check")
    ap.add_argument("--keep-secrets", action="store_true", help="only reset metadata")
    args = ap.parse_args(argv)

    db = pathlib.Path(os.path.expanduser(args.db))
    if not db.exists():
        die(f"state database not found: {db}")

    running = vscode_running()
    if running and not args.allow_running:
        die("VS Code is running (" + ", ".join(running) + "). Quit it completely first.")

    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        secret_rows = roo_secret_rows(con)
        raw, state = load_roo_state(con)
    finally:
        con.close()

    if state is None:
        die(f"no {ROO_STATE_KEY} row in {db} (is this the right profile?)")

    names = [m.get("name") for m in state.get("listApiConfigMeta") or []]
    print(f"database: {db}")
    print(f"stored profiles: {len(names)}")
    if names:
        print("  " + ", ".join(str(n) for n in names))
    print(f"profile secret rows: {len(secret_rows)}")

    if args.dry_run:
        print("dry run: nothing changed")
        return 0

    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup = db.with_name(db.name + f".bak-roo-prune-{stamp}")
    shutil.copy2(db, backup)
    print(f"backup: {backup}")

    con = sqlite3.connect(db)
    try:
        with con:
            if not args.keep_secrets:
                con.execute(
                    "delete from ItemTable where key like ? and key like ? and key like ?",
                    (f"{SECRET_PREFIX}%", "%rooveterinaryinc.roo-cline%", f"%{ROO_SECRET_KEY}%"),
                )
            state["listApiConfigMeta"] = []
            state["currentApiConfigName"] = ""
            state.pop("id", None)
            for field in ACTIVE_PROFILE_FIELDS:
                state.pop(field, None)
            con.execute(
                "update ItemTable set value=? where key=?",
                (json.dumps(state, separators=(",", ":")), ROO_STATE_KEY),
            )

        leftovers = roo_secret_rows(con)
        _, check = load_roo_state(con)
    finally:
        con.close()

    if leftovers:
        print(f"warning: {len(leftovers)} profile secret row(s) remain", file=sys.stderr)
    if check and (check.get("listApiConfigMeta") or check.get("currentApiConfigName")):
        print("warning: profile metadata still present", file=sys.stderr)

    print("cleared provider profiles (tasks, modes and prompts untouched)")
    print('next: open VS Code -> Command Palette -> "Roo Code: Import Settings"')
    print("      then delete the JSON file (it contains the router key)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
