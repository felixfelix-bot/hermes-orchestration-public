#!/usr/bin/env python3
"""D-121 P2 item 2.4: the kind-30301 kanbanstr mirror must be READ-ONLY.

Proves `update_local_task_status` cannot mutate a board DB without an explicit
opt-in, and that the opt-in still works when deliberately requested.
"""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "kanbanstr_sync", REPO / "scripts" / "net4sats_kanbanstr_sync.py")
k = importlib.util.module_from_spec(spec)
spec.loader.exec_module(k)


def _make_board(tmp: Path, slug: str, task_id: str, status: str) -> Path:
    board = tmp / slug
    board.mkdir(parents=True, exist_ok=True)
    db = board / "kanban.db"
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT, title TEXT)")
    c.execute("INSERT INTO tasks (id, status, title) VALUES (?,?,?)", (task_id, status, "t"))
    c.commit()
    c.close()
    return db


def _status(db: Path, task_id: str) -> str:
    c = sqlite3.connect(str(db))
    row = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    c.close()
    return row[0]


def test_gate_is_off_by_default():
    os.environ.pop(k.INBOUND_WRITES_ENV, None)
    assert k.inbound_writes_enabled() is False
    assert k.inbound_writes_enabled(cli_flag=False) is False


def test_gate_opens_only_with_explicit_optin():
    os.environ.pop(k.INBOUND_WRITES_ENV, None)
    assert k.inbound_writes_enabled(cli_flag=True) is True
    os.environ[k.INBOUND_WRITES_ENV] = "1"
    try:
        assert k.inbound_writes_enabled() is True
    finally:
        os.environ.pop(k.INBOUND_WRITES_ENV, None)


def test_inbound_is_refused_by_default(tmp_path, capsys):
    os.environ.pop(k.INBOUND_WRITES_ENV, None)
    k.BOARDS_DIR = tmp_path
    k._INBOUND_WRITES_CLI = False
    db = _make_board(tmp_path, "b", "t_abc123", "todo")
    assert k.update_local_task_status("b", "n4s-t_abc123", "done") is False
    assert _status(db, "t_abc123") == "todo", "read-only mirror mutated the board!"
    out = capsys.readouterr().out
    assert "READ-ONLY" in out, out


def test_inbound_applies_when_explicitly_opted_in(tmp_path):
    os.environ.pop(k.INBOUND_WRITES_ENV, None)
    k.BOARDS_DIR = tmp_path
    k._INBOUND_WRITES_CLI = True
    try:
        db = _make_board(tmp_path, "b2", "t_def456", "todo")
        assert k.update_local_task_status("b2", "n4s-t_def456", "done") is True
        assert _status(db, "t_def456") == "done"
    finally:
        k._INBOUND_WRITES_CLI = False


def test_env_optin_also_applies(tmp_path):
    os.environ[k.INBOUND_WRITES_ENV] = "1"
    k.BOARDS_DIR = tmp_path
    k._INBOUND_WRITES_CLI = False
    try:
        db = _make_board(tmp_path, "b3", "t_ghi789", "todo")
        # NOTE: the argument is a KANBANSTR column id ("inprogress"), not a
        # Hermes status — "running" is not a key in REVERSE_STATUS_MAP.
        assert k.update_local_task_status("b3", "n4s-t_ghi789", "inprogress") is True
        assert _status(db, "t_ghi789") == "running"
    finally:
        os.environ.pop(k.INBOUND_WRITES_ENV, None)


def test_non_n4s_dtag_is_ignored(tmp_path):
    os.environ.pop(k.INBOUND_WRITES_ENV, None)
    k.BOARDS_DIR = tmp_path
    k._INBOUND_WRITES_CLI = False
    _make_board(tmp_path, "b4", "t_xyz000", "todo")
    assert k.update_local_task_status("b4", "some-other-tag", "done") is False


if __name__ == "__main__":
    import tempfile
    import traceback
    n = 0
    for name, f in sorted(globals().items()):
        if not name.startswith("test_") or not callable(f):
            continue
        nargs = f.__code__.co_argcount
        try:
            if nargs == 1:
                with tempfile.TemporaryDirectory() as d:
                    f(Path(d))
            elif nargs == 2:
                with tempfile.TemporaryDirectory() as d:
                    class _Cap:
                        def readouterr(self):
                            return type("R", (), {"out": "", "err": ""})()
                    f(Path(d), _Cap())
            else:
                f()
        except AssertionError:
            print(f"FAIL {name}")
            traceback.print_exc()
            raise SystemExit(1)
        n += 1
        print(f"PASS {name}")
    print(f"\n{n} checks passed")
