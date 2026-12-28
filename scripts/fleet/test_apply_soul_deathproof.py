#!/usr/bin/env python3
"""Unit tests for apply_soul_deathproof (propagate the death-proof block).

Run: python3 scripts/fleet/test_apply_soul_deathproof.py
"""
from __future__ import annotations

import importlib.util
import json
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


asd = _load("apply_soul_deathproof")

SRC = ("# SOUL\n\n" + asd.START + "\n## Death-Proof\nbody line\n"
       + asd.END + "\n\n# Persona\n")


def test_extract_and_has_block():
    assert asd.extract_block(SRC).startswith(asd.START)
    assert asd.extract_block(SRC).endswith(asd.END)
    assert asd.extract_block("# SOUL\nno markers\n") is None
    assert asd.has_block(SRC) is True


def test_managed_souls_excludes_reviewers(tmp_path=None):
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        for n in ("worker-a", "worker-reviewer-glm", "manager"):
            (d / n).mkdir()
            (d / n / "SOUL.md").write_text("# SOUL\n")
        souls = {s.parent.name for s in asd.managed_souls(
            d, ["worker-*", "manager"], ["worker-reviewer-*"])}
        assert souls == {"worker-a", "manager"}


def test_apply_is_idempotent_and_skips_present(tmp_path=None):
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        src = d / "worker-base"
        src.mkdir()
        (src / "SOUL.md").write_text(SRC)
        for n in ("worker-a", "worker-b"):
            (d / n).mkdir()
            (d / n / "SOUL.md").write_text("# SOUL\n")
        (d / "worker-c").mkdir()
        (d / "worker-c" / "SOUL.md").write_text("# SOUL\n" + asd.START + "\nX\n" + asd.END + "\n")
        rc = asd.main(["--source", str(src / "SOUL.md"), "--profiles-dir", str(d),
                       "--map", str(HERE.parents[1] / "state" / "fleet" / "worker_caps.json"),
                       "--apply"])
        assert rc == 0
        assert asd.has_block((d / "worker-a" / "SOUL.md").read_text())
        assert asd.has_block((d / "worker-b" / "SOUL.md").read_text())
        # worker-c unchanged (already had a block; not duplicated)
        assert (d / "worker-c" / "SOUL.md").read_text().count(asd.START) == 1
        # second pass: no drift
        assert asd.main(["--source", str(src / "SOUL.md"), "--profiles-dir", str(d),
                         "--map", str(HERE.parents[1] / "state" / "fleet" / "worker_caps.json"),
                         "--check"]) == 0


def test_source_worker_base_has_block():
    src = HERE.parents[1] / "state" / "worker-base" / "SOUL.md"
    assert asd.extract_block(src.read_text())


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                if fn.__code__.co_argcount:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
