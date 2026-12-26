#!/usr/bin/env python3
"""Regression: kanban_git.export must be idempotent.

2026-10-06: a volatile ``_exported_at`` field was written into every task JSON,
so every sync rewrote all ~6.5k task files and the board repo grew to 17M git
objects. ``export()`` must not change any file when the source board is
unchanged, and must never emit a per-export timestamp.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
KG_PATH = Path(os.environ.get("KG_PATH", HERE.parent / "scripts" / "fleet" / "kanban_git.py"))


def _load():
    spec = importlib.util.spec_from_file_location("kanban_git_under_test", KG_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=False)


def _make_board(boards_root: Path, board: str = "demo") -> None:
    bdir = boards_root / board
    bdir.mkdir(parents=True)
    (bdir / "board.json").write_text('{"name": "Demo"}')
    con = sqlite3.connect(bdir / "kanban.db")
    con.execute("CREATE TABLE tasks (id TEXT, status TEXT, assignee TEXT, title TEXT)")
    con.execute("INSERT INTO tasks VALUES ('t_1', 'todo', NULL, 'first')")
    con.commit()
    con.close()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    return repo


def test_export_is_idempotent(tmp_path):
    kg = _load()
    repo = _init_repo(tmp_path)
    boards_root = tmp_path / "boards"
    _make_board(boards_root)

    assert kg.export(repo, boards_root) > 0
    _git(repo, "add", "-A")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                    "-c", "core.hooksPath=/dev/null",
                    "commit", "-q", "-m", "first"], check=True)

    # unchanged source -> export must leave the working tree clean
    kg.export(repo, boards_root)
    dirty = _git(repo, "status", "--porcelain").stdout.strip()
    assert dirty == "", dirty


def test_export_has_no_volatile_timestamp(tmp_path):
    kg = _load()
    repo = _init_repo(tmp_path)
    boards_root = tmp_path / "boards"
    _make_board(boards_root)

    kg.export(repo, boards_root)
    task = json.loads((repo / "boards" / "demo" / "tasks" / "t_1.json").read_text())
    assert "_exported_at" not in task
    assert task["_board"] == "demo"


def test_second_export_reports_zero_written(tmp_path):
    kg = _load()
    repo = _init_repo(tmp_path)
    boards_root = tmp_path / "boards"
    _make_board(boards_root)

    kg.export(repo, boards_root)
    assert kg.export(repo, boards_root) == 0
