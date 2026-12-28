#!/usr/bin/env python3
"""Unit tests for fleet_home_guard (§14.3). Run:
  python3 -m pytest tests/test_fleet_home_guard.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, HERE.parent / "scripts" / "fleet" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


hg = _load("fleet_home_guard")


def test_looks_fake():
    assert hg.looks_fake("mre-ci-fakehome")
    assert hg.looks_fake("fake_home")
    assert hg.looks_fake("ci-probe-t2454")
    assert not hg.looks_fake("mf-consolidate-amp")


def test_find_and_purge(tmp_path):
    wt = tmp_path / "worktrees"
    # a leaked fake home (no .git) -> purge
    fake = wt / "mre-ci-fakehome" / ".hermes"
    (fake / "bot").mkdir(parents=True)
    (fake / "bot" / "zai_usage.db").write_text("x")
    # a real worktree with a .git file -> keep
    real = wt / "mf-consolidate-amp" / ".hermes"
    real.mkdir(parents=True)
    (wt / "mf-consolidate-amp" / ".git").write_text("gitdir: /x")
    # non-fake dir -> keep
    other = wt / "ngitwf-microfips" / ".hermes"
    other.mkdir(parents=True)

    found = hg.find_fake_homes(wt)
    assert found == [fake], found

    msgs = hg.run(wt, dry_run=True)
    assert fake.exists() and any("would purge" in m for m in msgs)

    msgs = hg.run(wt, dry_run=False)
    assert not fake.exists()
    assert real.exists() and other.exists()
    assert any("purged" in m for m in msgs)


def test_home_is_leaked(tmp_path):
    wt = tmp_path / "worktrees"
    inside = wt / "mre-ci-fakehome"
    inside.mkdir(parents=True)
    assert hg.home_is_leaked(inside, wt)
    assert not hg.home_is_leaked(tmp_path / "realhome", wt)


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if fn.__code__.co_argcount:
                    import tempfile
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
