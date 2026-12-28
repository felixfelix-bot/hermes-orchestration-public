#!/usr/bin/env python3
"""Unit tests for the fail-closed secret denylist (§16.5/§17.3). Run:
  python3 -m pytest tests/test_fleet_store_policy.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "sp", HERE.parent / "scripts" / "fleet" / "fleet_store_policy.py")
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)


def test_real_secret_paths_are_denied():
    assert sp.is_denied("~/.hermes/.ngit-new-key")
    assert sp.is_denied("~/.hermes/profiles/manager/.blossom-key")
    assert sp.is_denied("~/.config/gh/hosts.yml")
    assert sp.is_denied("~/.local/share/keyrings/login.keyring")
    assert sp.is_denied("/home/x/auth.json")
    assert sp.is_denied("/home/x/.env.bak-2026")
    assert sp.is_denied("~/.nomail_nsec")
    assert sp.is_denied("/home/x/server.pem")


def test_ordinary_paths_allowed():
    assert not sp.is_denied("/home/fleet/repos/foo/src/main.go")
    assert not sp.is_denied("/home/fleet/worktrees/x/target")


def test_tree_denied_finds_nested_secret(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.go").write_text("ok")
    (tmp_path / "src" / "auth.json").write_text('{"token":"x"}')
    hits = sp.tree_denied(tmp_path)
    assert any("auth.json" in h for h in hits)


def test_tree_denied_symlink_refused(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    hits = sp.tree_denied(tmp_path)
    assert any("symlink" in h for h in hits)


if __name__ == "__main__":
    import sys
    import tempfile
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if "tmp_path" in fn.__code__.co_varnames[:fn.__code__.co_argcount]:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
