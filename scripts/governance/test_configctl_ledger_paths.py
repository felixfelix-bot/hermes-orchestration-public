#!/usr/bin/env python3
"""Tests: configctl ledger paths must be home-relative.

The repo home-path gate rejects NEW absolute /home/<user>/ paths in committed
files (historical exposure is grandfathered), so a raw apply_file ledger entry
would block the commit. configctl must write ``~``-relative live paths.

Run: python3 -m pytest scripts/governance/test_configctl_ledger_paths.py -v
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load():
    spec = importlib.util.spec_from_file_location("configctl_ledger_mod", HERE / "configctl.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cc = _load()


def test_ledger_home_scrubs_home_prefix() -> None:
    home = os.path.expanduser("~")
    assert cc._ledger_home(home + "/.hermes/profiles/x/config.yaml") == \
        "~/.hermes/profiles/x/config.yaml"
    assert cc._ledger_home(home) == "~"


def test_ledger_home_leaves_other_paths() -> None:
    assert cc._ledger_home("/etc/hosts") == "/etc/hosts"
    assert cc._ledger_home("~/.hermes/x") == "~/.hermes/x"
    assert cc._ledger_home(None) is None


if __name__ == "__main__":
    import sys
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"] + sys.argv[1:]))
