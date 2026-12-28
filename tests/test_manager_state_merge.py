#!/usr/bin/env python3
"""Tests for manager_state_merge.py (post-migration state union).

Run: python3 -m pytest tests/test_manager_state_merge.py -q
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import manager_state_merge as m  # noqa: E402


def _mk(path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(path)
    c.execute("create table sessions (id text primary key, session_key text, "
              "cwd text, git_repo_root text, last_activity_at real)")
    c.execute("create table messages (id integer primary key, session_id text, "
              "role text, content text)")
    c.execute("create table state_meta (key text primary key, value text)")
    c.execute("create table system_prompts (hash text primary key, prompt text)")
    c.execute("create table session_model_usage (session_id text, model text, "
              "billing_provider text, billing_base_url text, billing_mode text, "
              "task text, api_call_count integer, last_seen real, "
              "primary key(session_id,model,billing_provider,billing_base_url,"
              "billing_mode,task))")
    c.execute("create table gateway_routing (scope text, session_key text, "
              "entry_json text, updated_at real, primary key(scope,session_key))")
    c.execute("create table delivery_obligations (obligation_id text primary key,"
              " updated_at real, state text)")
    c.execute("create table async_delegations (delegation_id text primary key, "
              "updated_at real, state text)")
    return c


def _seed_sessions(c):
    c.execute("insert into sessions values ('s1','g1','/home/fleet/x',"
              "'/home/fleet/repos/r', 100)")
    c.execute("insert into sessions values ('s2','g2','/home/fleet/y',"
              "'/home/fleet/repos/r', 500)")
    c.commit()


# ── unit-level ───────────────────────────────────────────────────────────────

def test_apply_path_map():
    pm = {"/home/fleet": "/home/fleet"}
    assert m.apply_path_map("/home/fleet/a", pm) == "/home/fleet/a"
    assert m.apply_path_map("/other", pm) == "/other"
    assert m.apply_path_map(None, pm) is None


def test_state_meta_freshness_prefers_turn_then_updated():
    v = json.dumps({"last_turn_at": 20, "updated_at": 10})
    assert m._state_meta_freshness(v) == 20
    assert m._state_meta_freshness(json.dumps({"updated_at": 5})) == 5
    assert m._state_meta_freshness("not json") is None


def test_merge_simple_table_prefers_newer_and_rewrites_paths(tmp_path):
    src, tgt = _mk(tmp_path / "s.db"), _mk(tmp_path / "t.db")
    _seed_sessions(src)
    tgt.execute("insert into sessions values ('s2','g2','/old', '/old', 100)")  # older
    tgt.execute("insert into sessions values ('s3','g3','/t', '/t', 9)")        # tgt-only
    tgt.commit()
    conflicts = []
    res = m.merge_simple_table(src, tgt, "sessions", ["id"], "last_activity_at",
                               ["cwd", "git_repo_root"],
                               {"/home/fleet": "/home/fleet"}, False, conflicts)
    assert res["inserted"] == 1 and res["updated"] == 1
    rows = {r[0]: r for r in tgt.execute(
        "select id, session_key, cwd, git_repo_root, last_activity_at from sessions")}
    assert rows["s1"][2] == "/home/fleet/x"          # path rewritten on insert
    assert rows["s2"][4] == 500                          # newer source won
    assert rows["s3"][4] == 9                            # tgt-only untouched
    assert conflicts == []


def test_merge_simple_table_reports_conflict_without_clear_newer(tmp_path):
    src, tgt = _mk(tmp_path / "s.db"), _mk(tmp_path / "t.db")
    _seed_sessions(src)
    # same id s1, divergent content, equal timestamps -> conflict, no change
    tgt.execute("insert into sessions values ('s1','DIFFERENT','/t','/t', 100)")
    tgt.commit()
    conflicts = []
    res = m.merge_simple_table(src, tgt, "sessions", ["id"], "last_activity_at",
                               [], {}, True, conflicts)
    assert res["conflicts"] == 1 and conflicts[0]["table"] == "sessions"
    assert tgt.execute("select session_key from sessions where id='s1'"
                       ).fetchone()[0] == "DIFFERENT"      # unchanged (dry-run)


def test_merge_messages_inserts_missing_and_flags_divergent(tmp_path):
    src, tgt = _mk(tmp_path / "s.db"), _mk(tmp_path / "t.db")
    src.executemany("insert into messages values (?,?,?,?)",
                    [(1, "s1", "user", "hi"), (2, "s1", "assistant", "yo"),
                     (3, "s1", "user", "new-on-src")])
    src.commit()
    tgt.executemany("insert into messages values (?,?,?,?)",
                    [(1, "s1", "user", "hi"), (2, "s1", "assistant", "DIFFERENT")])
    tgt.commit()
    conflicts = []
    tgt.execute("attach database ? as src", (str(tmp_path / "s.db"),))
    res = m.merge_messages(src, tgt, False, conflicts)
    assert res["inserted"] == 1
    assert res["conflicts"] == 1 and conflicts[0]["table"] == "messages"
    ids = [r[0] for r in tgt.execute("select id from messages order by id")]
    assert ids == [1, 2, 3]


def test_merge_sessions_json_unions_and_prefers_newer(tmp_path):
    sp = tmp_path / "s.json"
    tp = tmp_path / "t.json"
    sp.write_text(json.dumps({"_README": "x", "g1": {"last_activity_at": 10},
                              "g2": {"last_activity_at": 50}}))
    tp.write_text(json.dumps({"g1": {"last_activity_at": 99}, "g9": {"a": 1}}))
    conflicts = []
    res = m.merge_sessions_json(sp, tp, False, conflicts)
    assert res["inserted"] == 1 and res["updated"] == 0   # g2 new; g1 tgt newer
    out = json.loads(tp.read_text())
    assert out["g2"]["last_activity_at"] == 50
    assert out["g1"]["last_activity_at"] == 99
    assert "_README" not in out                            # underscore keys skipped


def test_merge_messages_rekeys_cross_session_id_collisions(tmp_path):
    # Both DBs continued the same id sequence post-migration: id 2 is session B
    # on source but session A on target -> benign collision, RE-KEY (append).
    src, tgt = _mk(tmp_path / "s.db"), _mk(tmp_path / "t.db")
    src.executemany("insert into messages values (?,?,?,?)",
                    [(1, "A", "user", "hi"), (2, "B", "user", "from-B")])
    src.commit()
    tgt.executemany("insert into messages values (?,?,?,?)",
                    [(1, "A", "user", "hi"), (2, "A", "assistant", "from-A")])
    tgt.commit()
    conflicts = []
    tgt.execute("attach database ? as src", (str(tmp_path / "s.db"),))
    res = m.merge_messages(src, tgt, False, conflicts)
    assert res["rekeyed"] == 1 and res["conflicts"] == 0 and conflicts == []
    rows = list(tgt.execute("select id, session_id, content from messages order by id"))
    assert (2, "A", "from-A") in [(r[0], r[1], r[2]) for r in rows]
    assert ("from-B") in [r[2] for r in rows]              # source row kept, re-keyed
    assert len(rows) == 3


def test_run_merge_end_to_end_dry_run_then_apply(tmp_path):
    src_p, tgt_p = tmp_path / "s.db", tmp_path / "t.db"
    src, tgt = _mk(src_p), _mk(tgt_p)
    _seed_sessions(src)
    src.execute("insert into state_meta values ('goal:g1', ?)",
                (json.dumps({"last_turn_at": 5, "status": "active"}),))
    src.commit()
    tgt.commit()
    src.close(); tgt.close()
    r1 = m.run_merge(src_p, tgt_p, None, None, {}, True)
    assert r1["tables"]["sessions"]["inserted"] == 2
    c = sqlite3.connect(tgt_p)
    assert c.execute("select count(*) from sessions").fetchone()[0] == 0  # dry-run
    c.close()
    r2 = m.run_merge(src_p, tgt_p, None, None, {}, False)
    c = sqlite3.connect(tgt_p)
    assert c.execute("select count(*) from sessions").fetchone()[0] == 2
    assert c.execute("select count(*) from state_meta").fetchone()[0] == 1
    c.close()
    assert r2["conflict_count"] == 0
