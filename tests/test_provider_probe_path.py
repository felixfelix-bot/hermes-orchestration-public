#!/usr/bin/env python3
"""D-140: the provider probe must write where the router reads it.

flat_router reads ``Path(flat_router).parent/provider_probe.json`` (=
``~/.hermes/bot/provider_probe.json``, since zai-proxy runs with HERMES_HOME
unset). The probe previously wrote ``$HERMES_HOME/bot/provider_probe.json``,
which under the manager-profile cron was ``~/.hermes/profiles/manager/bot/`` —
a path the router never reads, silently disabling probe health. Run:
  /usr/bin/python3 -m pytest tests/test_provider_probe_path.py -q
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "fleet"


def _load():
    spec = importlib.util.spec_from_file_location(
        "provider_probe", HERE / "provider_probe.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_out_is_canonical_not_profile(monkeypatch, tmp_path):
    monkeypatch.delenv("PROVIDER_PROBE_OUT", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "manager"))
    m = _load()
    canonical = Path(os.path.expanduser("~/.hermes/bot/provider_probe.json"))
    assert m.OUT == canonical, m.OUT
    assert "profiles" not in str(m.OUT)
    assert m.OUT.name == "provider_probe.json"


def test_out_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom" / "probe.json"
    monkeypatch.setenv("PROVIDER_PROBE_OUT", str(target))
    m = _load()
    assert m.OUT == target
