#!/usr/bin/env python3
"""apply_board_flags clears managed flags dropped from the map (2026-10-16).

Regression: the balloon board kept a stale `no_llm_dispatch: true` after the flag
was dropped from state/fleet/board_flags.json — because the applier only SET
flags present in the map and never CLEARED a managed flag that was removed. That
stale flag silently blocks dispatch. `_managed_flags` + null/absent clearing
fixes it.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path


def _load():
    p = Path(__file__).resolve().parent / "apply_board_flags.py"
    spec = importlib.util.spec_from_file_location("apply_board_flags", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(m, root: Path, mapping: dict, dry: bool = False) -> int:
    os.environ["HERMES_HOME"] = str(root.parent)
    m.HERMES = root.parent
    m.BOARDS_ROOT = root
    # map file + out capture
    mp = root.parent / "map.json"
    mp.write_text(json.dumps(mapping))
    import sys
    old = sys.argv
    sys.argv = ["apply_board_flags.py", "--map", str(mp)] + (["--dry-run"] if dry else [])
    try:
        return m.main()
    finally:
        sys.argv = old


def test_removed_managed_flag_is_cleared(tmp_path):
    m = _load()
    boards = tmp_path / "kanban" / "boards" / "balloon"
    boards.mkdir(parents=True)
    (boards / "board.json").write_text(json.dumps(
        {"slug": "balloon", "no_llm_dispatch": True, "repo": "balloon-fresh"}))
    rc = _run(m, tmp_path / "kanban" / "boards", {
        "_managed_flags": ["no_llm_dispatch"],
        "balloon": {"no_llm_dispatch": None}})
    assert rc == 0
    cfg = json.loads((boards / "board.json").read_text())
    assert "no_llm_dispatch" not in cfg, cfg
    assert cfg.get("repo") == "balloon-fresh"  # untouched keys preserved


def test_flag_absent_from_entry_is_cleared(tmp_path):
    m = _load()
    boards = tmp_path / "kanban" / "boards" / "balloon"
    boards.mkdir(parents=True)
    (boards / "board.json").write_text(json.dumps(
        {"slug": "balloon", "no_llm_dispatch": True}))
    _run(m, tmp_path / "kanban" / "boards", {
        "_managed_flags": ["no_llm_dispatch"], "balloon": {}})
    assert "no_llm_dispatch" not in json.loads((boards / "board.json").read_text())


def test_set_still_works(tmp_path):
    m = _load()
    boards = tmp_path / "kanban" / "boards" / "t"
    boards.mkdir(parents=True)
    (boards / "board.json").write_text(json.dumps({"slug": "t"}))
    _run(m, tmp_path / "kanban" / "boards", {
        "_managed_flags": [], "t": {"dispatch_priority": 100}})
    assert json.loads((boards / "board.json").read_text())["dispatch_priority"] == 100


def test_unmanaged_null_key_is_not_deleted(tmp_path):
    m = _load()
    boards = tmp_path / "kanban" / "boards" / "t"
    boards.mkdir(parents=True)
    (boards / "board.json").write_text(json.dumps({"slug": "t", "keep": "x"}))
    # 'keep' is NOT managed -> null must NOT delete it (keeps prior assign semantics)
    _run(m, tmp_path / "kanban" / "boards", {
        "_managed_flags": [], "t": {"keep": None}})
    cfg = json.loads((boards / "board.json").read_text())
    assert "keep" in cfg, cfg


def test_managed_null_deletes_even_with_empty_declaration_list(tmp_path):
    m = _load()
    boards = tmp_path / "kanban" / "boards" / "t"
    boards.mkdir(parents=True)
    (boards / "board.json").write_text(json.dumps({"slug": "t", "no_llm_dispatch": True}))
    # managed flag, but no explicit entry for it -> absent -> cleared
    _run(m, tmp_path / "kanban" / "boards", {
        "_managed_flags": ["no_llm_dispatch"], "t": {}})
    assert "no_llm_dispatch" not in json.loads((boards / "board.json").read_text())


def test_malformed_managed_flags_rejected(tmp_path):
    m = _load()
    boards = tmp_path / "kanban" / "boards" / "t"
    boards.mkdir(parents=True)
    (boards / "board.json").write_text(json.dumps({"slug": "t"}))
    # Non-list, list-of-non-str, and an explicitly present falsy value are all
    # malformed (only an ABSENT key defaults to no-managed-flags).
    for bad in ("no_llm_dispatch", {"no_llm_dispatch": 1}, 5, None, False, 0, "",
                ["ok", 5], [None]):
        bj = boards / "board.json"
        before = bj.read_bytes()
        rc = _run(m, tmp_path / "kanban" / "boards",
                  {"_managed_flags": bad, "t": {"dispatch_priority": 1}})
        assert rc == 2, (bad, rc)
        assert bj.read_bytes() == before, f"rejected input wrote to board: {bad!r}"
    # An empty LIST is valid (no managed flags); an ABSENT key also defaults to none.
    assert _run(m, tmp_path / "kanban" / "boards",
                {"_managed_flags": [], "t": {}}) == 0
    assert _run(m, tmp_path / "kanban" / "boards", {"t": {}}) == 0


if __name__ == "__main__":
    import pytest, sys as _s
    raise SystemExit(pytest.main([__file__, "-q"]))
