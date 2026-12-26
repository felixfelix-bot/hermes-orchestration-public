#!/usr/bin/env python3
"""bao_kv_merge_put.py — merge-safe KV-v2 write for OpenBao.

WHY THIS EXISTS
---------------
`bao kv put secret/fleet/providers KEY=value` REPLACES the whole secret version.
Supplying one field silently DELETES every other field in that secret. On this
fleet `secret/fleet/providers` holds 18 live fields (GH_TOKEN, MATRIX_PASSWORD,
TELNYX_API_KEY, ...), so a single-field `kv put` is a fleet-wide secret-loss
event.

This tool implements the safe form instead:
    read current data  ->  merge the changed field(s)  ->  write ALL fields back

It also refuses to run without an explicit --yes, and prints the resulting field
set (names only, never values) so a mistake is visible before it matters.

USAGE
-----
    # set one field, preserving the other 17
    bao_kv_merge_put.py --path secret/fleet/providers \
        --set DEEPINFRA_API_KEY --value-file /path/to/new.key --yes

    # read the value from an env var instead of a file
    bao_kv_merge_put.py --path secret/fleet/providers \
        --set DEEPINFRA_API_KEY --value-env NEW_DI_KEY --yes

    # dry run (default): show what WOULD change, names only
    bao_kv_merge_put.py --path secret/fleet/providers --set FOO --value-env V

    # add a field that does not exist yet (e.g. giving OPENROUTER_API_KEY an
    # OpenBao home instead of the plaintext .env)
    bao_kv_merge_put.py --path secret/fleet/providers \
        --set OPENROUTER_API_KEY --value-file /run/secrets/or.key --yes

AUTH
----
Needs a token with `update` capability on the path. The node AppRole is
read-only BY DESIGN (roles/02-secrets-openbao: `capabilities = ["read"]`), so
this must run with the root token or a dedicated write AppRole. Supply via
OPENBAO_TOKEN / OPENBAO_TOKEN_FILE, or --token-file.

SAFETY
------
- Default is dry-run; writing requires --yes.
- Never prints secret values, only field NAMES and counts.
- Refuses to write an empty value (a typo would otherwise blank a live key).
- Verifies the write by re-reading and confirming field count did not shrink.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_ADDR = "http://127.0.0.1:8200"


def _addr() -> str:
    return os.environ.get("OPENBAO_ADDR", DEFAULT_ADDR).rstrip("/")


def _request(method: str, path: str, token: str, data: dict | None = None) -> dict:
    url = f"{_addr()}/v1/{path.lstrip('/')}"
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method=method)
    req.add_header("X-Vault-Token", token)
    if body:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"{}")


def _to_kv_v2(path: str) -> str:
    """Accept either 'secret/fleet/providers' or a full 'secret/data/...' path."""
    p = path.strip("/")
    if "/data/" in p:
        return p
    parts = p.split("/", 1)
    if len(parts) != 2:
        raise SystemExit(f"cannot infer KV-v2 path from {path!r}")
    return f"{parts[0]}/data/{parts[1]}"


def _token(args) -> str:
    if args.token_file:
        return Path(args.token_file).read_text().strip()
    t = os.environ.get("OPENBAO_TOKEN", "").strip()
    if t:
        return t
    f = os.environ.get("OPENBAO_TOKEN_FILE", "")
    if f and Path(f).is_file():
        return Path(f).read_text().strip()
    return ""


def _read_value(args) -> str:
    if args.value_file:
        return Path(args.value_file).read_text().strip()
    if args.value_env:
        return os.environ.get(args.value_env, "").strip()
    if args.value is not None:
        return args.value
    raise SystemExit("need one of --value-file / --value-env / --value")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="merge-safe OpenBao KV-v2 write")
    ap.add_argument("--path", required=True,
                    help="logical path, e.g. secret/fleet/providers")
    ap.add_argument("--set", required=True, help="field name to set/update")
    ap.add_argument("--value-file", help="read the value from this file")
    ap.add_argument("--value-env", help="read the value from this env var")
    ap.add_argument("--value", help="literal value (avoid: lands in argv/shell history)")
    ap.add_argument("--token-file", help="file holding an OpenBao token")
    ap.add_argument("--yes", action="store_true", help="actually write (default: dry-run)")
    args = ap.parse_args(argv)

    token = _token(args)
    if not token:
        print("ERROR: no OpenBao token (set OPENBAO_TOKEN / OPENBAO_TOKEN_FILE "
              "or pass --token-file). The node AppRole is READ-ONLY by design, "
              "so this needs the root token or a write AppRole.", file=sys.stderr)
        return 2

    path = _to_kv_v2(args.path)

    # 1. READ current data (this is the step `kv put` skips, and why it is unsafe)
    try:
        resp = _request("GET", path, token)
    except urllib.error.HTTPError as e:
        print(f"ERROR: read failed HTTP {e.code}: {e.read()[:200]!r}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"ERROR: cannot reach OpenBao at {_addr()}: {type(e).__name__}: {e}",
              file=sys.stderr)
        return 2

    current = (resp.get("data") or {}).get("data")
    if not isinstance(current, dict):
        print(f"ERROR: no data at {path} (KV-v2 path correct?)", file=sys.stderr)
        return 2

    before = sorted(current.keys())

    # 2. MERGE — start from current, so every untouched field survives
    value = _read_value(args)
    if not value:
        print(f"ERROR: refusing to write an EMPTY value for {args.set} — "
              "that would blank a live key. Check the value source.", file=sys.stderr)
        return 2

    merged = dict(current)
    action = "UPDATE" if args.set in merged else "ADD"
    merged[args.set] = value
    after = sorted(merged.keys())

    print(f"path:        {path}")
    print(f"action:      {action} {args.set} (value length {len(value)}, not shown)")
    print(f"fields before: {len(before)}")
    print(f"fields after:  {len(after)}")
    lost = set(before) - set(after)
    gained = set(after) - set(before)
    if lost:
        print(f"!! WOULD LOSE: {sorted(lost)}", file=sys.stderr)
        return 3
    if gained:
        print(f"gaining:     {sorted(gained)}")

    if not args.yes:
        print("\nDRY RUN — nothing written. Re-run with --yes to apply.")
        return 0

    # 3. WRITE all fields back
    try:
        _request("POST", path, token, {"data": merged})
    except urllib.error.HTTPError as e:
        print(f"ERROR: write failed HTTP {e.code}: {e.read()[:200]!r}", file=sys.stderr)
        print("Hint: 'permission denied' means this token lacks `update` on the "
              "path — the node AppRole is read-only by design.", file=sys.stderr)
        return 2

    # 4. VERIFY — re-read and confirm no field was lost
    resp = _request("GET", path, token)
    final = (resp.get("data") or {}).get("data") or {}
    fkeys = sorted(final.keys())
    if set(fkeys) != set(after):
        print(f"WARNING: post-write fields differ from plan: {fkeys}", file=sys.stderr)
        return 4
    if args.set not in final or final.get(args.set) != value:
        print("WARNING: written value does not read back identical", file=sys.stderr)
        return 4

    print(f"\nOK: wrote {len(fkeys)} fields; {args.set} updated and verified "
          "(value not shown).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
