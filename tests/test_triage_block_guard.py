#!/usr/bin/env python3
"""Tests for triage_block_guard.py (triage dead-end detection)."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "tbg", ROOT / "scripts" / "fleet" / "triage_block_guard.py")
tbg = importlib.util.module_from_spec(spec)
sys.modules["tbg"] = tbg
spec.loader.exec_module(tbg)
PASS = 0


def check(name, cond):
    global PASS
    assert cond, f"FAIL {name}"
    PASS += 1
    print(f"PASS {name}")


def _mkboard(root: Path, name: str, rows: list, links: list):
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(d / "kanban.db")
    c.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT, "
              "assignee TEXT, created_at REAL)")
    c.execute("CREATE TABLE task_links (parent_id TEXT, child_id TEXT)")
    c.executemany("INSERT INTO tasks VALUES (?,?,?,?,?)", rows)
    c.executemany("INSERT INTO task_links VALUES (?,?)", links)
    c.commit()
    c.close()


def main():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        now = 1_000_000.0
        _mkboard(d, "b1", [
            ("t_tri", "Blocking triage", "triage", "worker-x", now - 10 * 3600),
            ("t_child", "child", "todo", "worker-x", now - 10 * 3600),
            ("t_leaf", "leaf triage (no kids)", "triage", "worker-x", now - 99 * 3600),
            ("t_fresh", "fresh triage", "triage", "worker-x", now - 1 * 3600),
        ], [("t_tri", "t_child"), ("t_fresh", "t_child")])
        tbg.BOARDS = d

        rows = tbg.scan(min_age_h=6, now=now)
        ids = {r["id"] for r in rows}
        check("blocking_triage_found", "t_tri" in ids)
        check("childless_triage_excluded", "t_leaf" not in ids)
        check("fresh_triage_excluded", "t_fresh" not in ids)
        check("kids_counted", next(r for r in rows if r["id"] == "t_tri")["kids"] == 1)

        msg = tbg.format_message(rows, max_report=10)
        check("message_header", "block dependent chains" in msg)
        check("message_line", "t_tri" in msg and "b1" in msg)

        # auto-specify: worker roots specified; non-worker escalated; capped.
        tbg.SPECIFY_STATE = Path(d) / "spec_state.json"
        rr = tbg.auto_specify([
            {"board": "b", "id": "t_w", "assignee": "worker-base", "title": "w"},
            {"board": "b", "id": "t_m", "assignee": "manager", "title": "m"},
        ], max_n=10, dry=True)
        check("specify_worker", rr["specified"] == ["t_w"])
        check("escalate_nonworker",
              len(rr["escalate"]) == 1 and rr["escalate"][0]["id"] == "t_m")
        many = [{"board": "b", "id": f"t{i}", "assignee": "worker-x", "title": ""}
                for i in range(20)]
        check("specify_capped", len(tbg.auto_specify(many, max_n=10, dry=True)["specified"]) == 10)
        # per-card cap: a recorded attempt is not retried
        tbg._save(tbg.SPECIFY_STATE, {"t_w": {"attempts": 1}})
        rr2 = tbg.auto_specify(
            [{"board": "b", "id": "t_w", "assignee": "worker-base", "title": "w"}],
            max_n=10, dry=True)
        check("per_card_cap", "t_w" in rr2["skipped"] and not rr2["specified"])

    print(f"\n{PASS} checks passed")


if __name__ == "__main__":
    main()
