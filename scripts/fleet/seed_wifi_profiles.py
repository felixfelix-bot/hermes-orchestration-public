#!/usr/bin/env python3
"""seed_wifi_profiles.py — export, back up (sops), and publish the WiFi set.

The secured WiFi profile set (ADR-020 / D-171) has one export source — the
controller's root-owned netplan — and two destinations:

* ``state/sops/wifi-profiles.enc.yaml`` — the encrypted backup that survives
  OpenBao loss (ciphertext only, age recipient from ``.sops.yaml``),
* ``secret/fleet/wifi-profiles`` in OpenBao — the runtime source role 71 reads.

Run on the controller (needs root to read the netplan source):

  sudo python3 seed_wifi_profiles.py --repo ~/hermes-orchestration
  sudo python3 seed_wifi_profiles.py --repo ~/hermes-orchestration \\
      --openbao --openbao-token-file /root/.hermes/openbao-root

`--openbao` is skipped cleanly when no token is available (the sops backup still
lands). Passwords are never printed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=120, **kw)


def export_profiles(export_script: str) -> list[dict]:
    r = _run([sys.executable, export_script])
    if r.returncode != 0:
        raise RuntimeError(f"export failed: {(r.stderr or '').strip()[:200]}")
    data = json.loads(r.stdout or "[]")
    return data.get("profiles", data) if isinstance(data, dict) else data


def encrypt_to_sops(profiles: list[dict], out_path: Path, repo: Path,
                    sops_bin: str) -> None:
    """Write the sops-encrypted backup. Uses a 0600 temp for the plaintext."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".json", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump({"profiles": profiles}, fh)
        os.chmod(tmp, 0o600)
        override = str(out_path)
        r = _run([sops_bin, "--encrypt", "--input-type", "json", "--output-type",
                  "yaml", "--filename-override", override, tmp], cwd=str(repo))
        if r.returncode != 0:
            raise RuntimeError(f"sops encrypt failed: {(r.stderr or '').strip()[:200]}")
        out_path.write_text(r.stdout)
        os.chmod(out_path, 0o644)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def put_openbao(profiles: list[dict], url: str, token: str,
                name: str, field: str) -> int:
    body = json.dumps({"data": {field: json.dumps(profiles)}}).encode()
    req = urllib.request.Request(f"{url.rstrip('/')}/v1/secret/data/{name}",
                                 data=body, method="POST")
    req.add_header("X-Vault-Token", token)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status


def _token(args) -> str:
    if args.openbao_token:
        return args.openbao_token
    if args.openbao_token_file and Path(args.openbao_token_file).is_file():
        return Path(args.openbao_token_file).read_text().strip()
    return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=str(Path.home() / "hermes-orchestration"))
    ap.add_argument("--export-script", default=None,
                    help="default <repo>/scripts/fleet/wifi_profiles_export.py "
                         "(run as root, so HOME may differ)")
    ap.add_argument("--sops-bin", default="/usr/local/bin/sops")
    ap.add_argument("--output", default=None,
                    help="default <repo>/state/sops/wifi-profiles.enc.yaml")
    ap.add_argument("--openbao", action="store_true")
    ap.add_argument("--openbao-url", default=os.environ.get("OPENBAO_ADDR",
                                                            "http://127.0.0.1:8200"))
    ap.add_argument("--openbao-token", default=os.environ.get("OPENBAO_TOKEN"))
    ap.add_argument("--openbao-token-file", default=os.environ.get("OPENBAO_TOKEN_FILE"))
    ap.add_argument("--secret-name", default="fleet/wifi-profiles")
    ap.add_argument("--field", default="profiles")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    repo = Path(args.repo)
    export_script = args.export_script or str(
        repo / "scripts" / "fleet" / "wifi_profiles_export.py")
    out = Path(args.output) if args.output else repo / "state/sops/wifi-profiles.enc.yaml"

    profiles = export_profiles(export_script)
    result = {"profiles": len(profiles), "sops_file": str(out),
              "sops_written": False, "openbao": "skipped"}

    if not args.dry_run:
        encrypt_to_sops(profiles, out, repo, args.sops_bin)
        result["sops_written"] = True

    if args.openbao:
        token = _token(args)
        if not token:
            result["openbao"] = "no-token"
        elif args.dry_run:
            result["openbao"] = "dry-run"
        else:
            code = put_openbao(profiles, args.openbao_url, token,
                               args.secret_name, args.field)
            result["openbao"] = f"http {code}"

    if args.json:
        print(json.dumps(result, indent=1))
    else:
        print(f"profiles={result['profiles']} sops={result['sops_file']} "
              f"written={result['sops_written']} openbao={result['openbao']}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"seed_wifi_profiles: {exc}", file=sys.stderr)
        raise SystemExit(1)
