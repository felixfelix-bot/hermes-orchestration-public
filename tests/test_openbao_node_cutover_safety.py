"""Guard: role 72 must target the T14 trust root and NOT clobber node creds.

Regression guard for the 2026-10-15 cutover: a converge of 72-openbao-node (or
the uniform playbook-node.yml) must never repoint nodes at the retired VPS or
overwrite their out-of-band (trust-root) AppRole credentials.
"""
from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULTS = ROOT / "roles" / "72-openbao-node" / "defaults" / "main.yml"
TASKS = ROOT / "roles" / "72-openbao-node" / "tasks" / "main.yml"


def test_defaults_target_t14_and_disable_cred_delivery():
    d = yaml.safe_load(DEFAULTS.read_text())
    assert d["openbao_approle_delivery_enabled"] is False
    url = d["openbao_mesh_url"]
    assert "fd79:f451" in url, "openbao_mesh_url must point at the T14 trust root"
    assert "fdb8:d8ff" not in url, "openbao_mesh_url must not point at the old VPS"


def test_credential_write_is_gated_and_scripts_are_not():
    t = TASKS.read_text()
    # decrypt + resolve + write all gated on delivery_enabled
    assert t.count("openbao_approle_delivery_enabled") >= 3
    # the helper/client installs must still happen (not behind the creds block)
    assert "fleet_secret.py" in t and "broker_request.py" in t
