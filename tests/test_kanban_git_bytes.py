"""Regression: `kanban_git._db_tasks` must return JSON-serializable rows.

2026-10-07: two boards stored a task ``body`` as a SQLite BLOB; ``export`` then
died with "Object of type bytes is not JSON serializable" and the whole board
sync was stuck (tree accumulated ~1.1k dirty files) for ~14h.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from pathlib import Path

KG = Path(__file__).resolve().parent.parent / "scripts" / "fleet" / "kanban_git.py"
_spec = importlib.util.spec_from_file_location("kanban_git_bytes_under_test", KG)
kg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kg)


def test_db_tasks_decodes_blob_body(tmp_path):
    db = tmp_path / "kanban.db"
    con = sqlite3.connect(db)
    con.execute("create table tasks (id text, body blob, status text)")
    con.execute("insert into tasks values (?, ?, ?)",
                ("t1", b"caf\xc3\xa9 blob body", "todo"))
    con.commit()
    con.close()

    tasks = kg._db_tasks(db)
    assert tasks and tasks[0]["body"] == "café blob body"
    json.dumps(tasks)  # must not raise (the old bug)


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        test_db_tasks_decodes_blob_body(Path(d))
    print("PASS db_tasks decodes blob body")
