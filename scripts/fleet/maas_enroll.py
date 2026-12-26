#!/usr/bin/env python3
"""maas_enroll.py — commission + deploy a laptop via MAAS, then hand it to Ansible.

Phase Q (isolated bench). The MAAS controller runs in an LXD VM on node-b; this
script drives the `maas` CLI from there and emits a machine-readable result.

Flow: commission (by MAC/system-id) -> tag + hostname -> deploy with the
state/fleet/provisioning/user-data.yaml template (identity only) -> wait ->
(once the laptop is on the main network) run `playbook-node.yml`.

Bounded, idempotent: re-running on an already-commissioned machine is a no-op
until the deploy step.

Usage:
  maas_enroll.py commission --mac AA:BB:CC:DD:EE:FF
  maas_enroll.py deploy --system-id <id> --hostname laptop-01 --ssh-key-file ~/.ssh/id_node-b.pub
  maas_enroll.py list
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
USER_DATA = HERE.parent.parent / "state" / "fleet" / "provisioning" / "user-data.yaml"


def maas(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["maas", "admin", *args], capture_output=True, text=True)


def _user_data(hostname: str, ssh_pubkey: str) -> str:
    txt = USER_DATA.read_text()
    return txt.replace("__HOSTNAME__", hostname).replace("__FLEET_SSH_PUBKEY__", ssh_pubkey.strip())


def cmd_commission(a) -> int:
    r = maas("machine", "commission", a.mac)
    print(json.dumps({"action": "commission", "mac": a.mac, "rc": r.returncode,
                      "out": (r.stdout or r.stderr).strip()}))
    return r.returncode


def cmd_deploy(a) -> int:
    key = Path(a.ssh_key_file).expanduser().read_text() if a.ssh_key_file else ""
    if a.hostname:
        maas("machine", "update", a.system_id, f"hostname={a.hostname}")
    ud = _user_data(a.hostname or "hermes-node", key)
    tmp = Path("/tmp") / f"maas-userdata-{a.system_id}.yaml"
    tmp.write_text(ud)
    r = maas("machine", "deploy", a.system_id, f"user_data=@{tmp}")
    print(json.dumps({"action": "deploy", "system_id": a.system_id,
                      "hostname": a.hostname, "rc": r.returncode,
                      "out": (r.stdout or r.stderr).strip()}))
    return r.returncode


def cmd_list(a) -> int:
    r = maas("machine", "read")
    print(r.stdout or r.stderr)
    return r.returncode


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("commission"); c.add_argument("--mac", required=True); c.set_defaults(fn=cmd_commission)
    d = sub.add_parser("deploy"); d.add_argument("--system-id", required=True)
    d.add_argument("--hostname", default=""); d.add_argument("--ssh-key-file", default="")
    d.set_defaults(fn=cmd_deploy)
    l = sub.add_parser("list"); l.set_defaults(fn=cmd_list)
    a = ap.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
