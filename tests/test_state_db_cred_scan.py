"""Tests for state_db_cred_scan.py — the CRED-H6 state-DB scrub.

Run with:  /usr/bin/python3 -m pytest tests/test_state_db_cred_scan.py -v

Hermetic: synthetic SQLite DBs under tmp_path, an injected rule file, no
dependency on the real ~/secrets/cred-scan-rules.json and no touch of any live
profile DB. Each test embeds its own throwaway literal (they are fixtures, not
credentials - the point of the suite is that a literal copied into the trigram
content table is reached and redacted).
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "sync"))

import state_db_cred_scan as scanner  # noqa: E402
import state_sync as ss  # noqa: E402

# Fixture literals (64-hex shaped so they exercise the hex path, but synthetic).
CRED = "a1" * 32
FIXTURE = "0" * 8 + "e2e" + "b" * 53


def write_rules(tmp_path, *entries):
    p = tmp_path / "rules.json"
    p.write_text(json.dumps({"rules": [
        {"id": rid, "literal": lit, "replacement": "RETRIEVE_FROM_VAULT", **extra}
        for rid, lit, extra in entries]}), encoding="utf-8")
    return str(p)


def make_db(path, literal, fixture=None):
    """The real fleet shape: messages + an external-content fts index + a
    *separate* trigram index whose content table is a plain table holding a
    verbatim copy of the message text."""
    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, "
                "role TEXT, content TEXT, tool_calls TEXT)")
    cur.execute("CREATE VIRTUAL TABLE messages_fts USING fts5("
                "content, tool_calls, content='messages', content_rowid='id')")
    cur.execute("CREATE TABLE messages_fts_trigram_src("
                "id INTEGER PRIMARY KEY, role TEXT, content TEXT, tool_calls TEXT)")
    cur.execute("CREATE VIRTUAL TABLE messages_fts_trigram USING fts5("
                "content, tool_calls, content='messages_fts_trigram_src', "
                "content_rowid='id', tokenize='trigram')")
    body = f"pw={literal} and key={literal}"
    cur.execute("INSERT INTO messages VALUES(1,'s1','assistant',?,NULL)", (body,))
    cur.execute("INSERT INTO messages_fts(rowid, content, tool_calls) VALUES(1,?,NULL)",
                (body,))
    cur.execute("INSERT INTO messages_fts_trigram_src VALUES(1,'assistant',?,NULL)",
                (body,))
    cur.execute("INSERT INTO messages_fts_trigram(rowid, content, tool_calls) "
                "VALUES(1,?,NULL)", (body,))
    if fixture:
        cur.execute("INSERT INTO messages VALUES(2,'s1','assistant',?,NULL)",
                    (f"fixture={fixture}",))
        cur.execute("INSERT INTO messages_fts_trigram_src VALUES(2,'assistant',?,NULL)",
                    (f"fixture={fixture}",))
    conn.commit()
    conn.close()


def col(path, sql):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# fts5 shadow classification (the coverage bug this suite exists for)
# --------------------------------------------------------------------------- #
def test_is_fts_shadow_matches_only_real_shadow_suffixes():
    roots = {"messages_fts": "", "messages_fts_trigram": ""}
    for name in ("messages_fts_data", "messages_fts_idx", "messages_fts_docsize",
                 "messages_fts_config", "messages_fts_content",
                 "messages_fts_trigram_data", "messages_fts_trigram_idx",
                 "messages_fts_trigram_docsize", "messages_fts_trigram_config"):
        assert scanner.is_fts_shadow(name, roots), f"{name} IS an fts5 shadow"
    # The two that a bare `root + "_"` prefix wrongly swallowed:
    assert not scanner.is_fts_shadow("messages_fts_trigram", roots)
    assert not scanner.is_fts_shadow("messages_fts_trigram_src", roots)
    assert not scanner.is_fts_shadow("messages", roots)
    assert not scanner.is_fts_shadow("messages_fts", roots)
    # Orphan roots (lost DDL) still shadow their own tables.
    assert scanner.is_fts_shadow("messages_fts_dead_data", {}, ("messages_fts_dead",))
    assert not scanner.is_fts_shadow("messages_fts_dead_src", {}, ("messages_fts_dead",))


def test_trigram_content_table_is_scanned_and_scrubbed(tmp_path):
    db = str(tmp_path / "state.db")
    make_db(db, CRED)
    rules = write_rules(tmp_path, ("cred", CRED, {}))
    report_path = tmp_path / "r.json"

    rc = scanner.main(["--db", db, "--rules", rules, "--apply", "--vacuum", "never",
                       "--json", str(report_path)])
    assert rc == 0
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    db_rep = rep["dbs"][0]

    # Pre-scan located the literal in the trigram content table too.
    assert db_rep["occurrences"] > 0
    assert any("messages_fts_trigram_src" in loc
               for loc in db_rep["per_location"]), db_rep["per_location"]
    assert db_rep["post_scan_hits"] == 0, db_rep["post_residue"]
    assert db_rep["post_per_location"] == {}
    # Logical scrub reached both copies of the text.
    assert CRED not in (col(db, "SELECT content FROM messages")[0][0])
    assert CRED not in (col(db, "SELECT content FROM messages_fts_trigram_src")[0][0])
    # ... and the bytes are gone too (secure_delete + rebuild, no VACUUM needed).
    assert CRED.encode() not in Path(db).read_bytes()
    assert all(v == "ok" for v in db_rep["fts_integrity"].values()), db_rep["fts_integrity"]
    assert not db_rep["errors"], db_rep["errors"]


def test_external_content_rebuild_is_deferred_to_the_end_of_the_pass(tmp_path):
    """The index must not be rebuilt from a content table the pass still has to fix."""
    db = str(tmp_path / "state.db")
    make_db(db, CRED)
    rules = write_rules(tmp_path, ("cred", CRED, {}))
    report_path = tmp_path / "r.json"
    scanner.main(["--db", db, "--rules", rules, "--apply", "--vacuum", "never",
                  "--json", str(report_path)])
    rep = json.loads(report_path.read_text(encoding="utf-8"))["dbs"][0]
    assert "messages_fts_trigram" in (rep["fts_rebuilt_in_pass"] or [])
    # The rebuilt index still answers a MATCH smoke test. The trigram index
    # covers content/tool_calls (not role), so probe a token that is in the
    # post-scrub content, not the role.
    rows = col(db, "SELECT rowid FROM messages_fts_trigram WHERE messages_fts_trigram "
                   "MATCH 'key'")
    assert rows == [(1,)], rows


# --------------------------------------------------------------------------- #
# rule scoping (CRED-H6 DoD item 5)
# --------------------------------------------------------------------------- #
def test_publish_only_rules_are_out_of_state_db_scope(tmp_path):
    db = str(tmp_path / "state.db")
    make_db(db, CRED, fixture=FIXTURE)
    rules = write_rules(tmp_path, ("cred", CRED, {}),
                        ("doc_fixture", FIXTURE, {"db_scan": False}))
    report_path = tmp_path / "r.json"

    scanner.main(["--db", db, "--rules", rules, "--json", str(report_path)])
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep["rules"] == 1 and rep["rules_total"] == 2
    assert rep["rules_publish_only_skipped"] == ["doc_fixture"]
    assert set(rep["dbs"][0]["per_rule"]) == {"cred"}, rep["dbs"][0]["per_rule"]
    # every counted occurrence is the in-scope literal, none is the fixture
    assert rep["total_occurrences"] == rep["dbs"][0]["per_rule"]["cred"] > 0, \
        "only the in-scope literal is counted"

    # --include-all-scopes re-audits the same DB with the fixture in scope.
    scanner.main(["--db", db, "--rules", rules, "--include-all-scopes",
                  "--json", str(report_path)])
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert set(rep["dbs"][0]["per_rule"]) == {"cred", "doc_fixture"}


def test_narrowing_the_db_scope_does_not_narrow_the_publish_path(tmp_path):
    """db_scan=false must not weaken redaction before a copy into the repo."""
    rules = ss.load_credential_rules(
        write_rules(tmp_path, ("cred", CRED, {}),
                    ("doc_fixture", FIXTURE, {"db_scan": False})))
    assert len(rules) == 2, "the rule stays in the set"
    out, hits = ss.redact_literals(f"a {CRED} b {FIXTURE} c", rules)
    assert CRED not in out and FIXTURE not in out
    assert hits == {"cred": 1, "doc_fixture": 1}
    assert [r["db_scan"] for r in rules if r["id"] == "doc_fixture"] == [False]


def test_rebuild_all_fts_rebuilds_indexes_with_no_hits(tmp_path):
    """Residue left by an earlier run: no logical hits, index bytes still dirty."""
    db = str(tmp_path / "state.db")
    make_db(db, CRED)
    rules = write_rules(tmp_path, ("cred", CRED, {}))
    scanner.main(["--db", db, "--rules", rules, "--apply", "--vacuum", "never"])
    rp = tmp_path / "r2.json"
    scanner.main(["--db", db, "--rules", rules, "--apply", "--vacuum", "never",
                  "--rebuild-all-fts", "--json", str(rp)])
    rep = json.loads(rp.read_text(encoding="utf-8"))["dbs"][0]
    assert rep["occurrences"] == 0, "second pass has nothing logical to find"
    assert set(rep["fts_rebuilt_in_pass"] or []) == {"messages_fts",
                                                    "messages_fts_trigram"}


def test_index_over_a_view_content_table_is_rebuilt(tmp_path):
    """The real fleet shape: the trigram index reads through a *view*, which is
    never scanned - so `content table in touched` cannot see it and the rebuild
    has to be driven by "anything was redacted"."""
    db = str(tmp_path / "state.db")
    conn = sqlite3.connect(db)
    cur = conn.cursor()
    cur.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT, "
                "role TEXT, content TEXT, tool_calls TEXT)")
    cur.execute("CREATE VIEW messages_fts_trigram_src AS "
                "SELECT id, role, content, tool_calls FROM messages")
    cur.execute("CREATE VIRTUAL TABLE messages_fts_trigram USING fts5("
                "content, tool_calls, content='messages_fts_trigram_src', "
                "content_rowid='id', tokenize='trigram')")
    cur.execute("INSERT INTO messages VALUES(1,'s1','assistant',?,NULL)",
                (f"pw={CRED} end",))
    conn.commit()
    conn.close()

    rules = write_rules(tmp_path, ("cred", CRED, {}))
    rp = tmp_path / "r.json"
    scanner.main(["--db", db, "--rules", rules, "--apply", "--vacuum", "never",
                  "--json", str(rp)])
    rep = json.loads(rp.read_text(encoding="utf-8"))["dbs"][0]
    assert rep["occurrences"] > 0
    assert rep["post_scan_hits"] == 0
    assert "messages_fts_trigram" in (rep["fts_rebuilt_in_pass"] or []), rep
    assert CRED.encode() not in Path(db).read_bytes()


# --------------------------------------------------------------------------- #
# busy_timeout (CRED-H6 DoD: non-negotiable on the live-held DBs)
# --------------------------------------------------------------------------- #
def test_busy_timeout_defaults_to_60s_and_is_configurable(tmp_path):
    db = str(tmp_path / "state.db")
    make_db(db, CRED)
    # Some builds compile in SQLITE_SECURE_DELETE, so the *default* is 1 (this
    # host's python is one). The scanner must not touch it when not applying -
    # compare against this build's own default rather than hard-coding 0.
    _c = sqlite3.connect(":memory:")
    secure_delete_default = _c.execute("PRAGMA secure_delete").fetchone()[0]
    _c.close()
    conn = scanner.connect(db, apply_=False)
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 60000
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == secure_delete_default
    finally:
        conn.close()

    rules = write_rules(tmp_path, ("cred", CRED, {}))
    scanner.main(["--db", db, "--rules", rules, "--busy-timeout", "1500"])
    assert scanner.BUSY_TIMEOUT[0] == 1500
    conn = scanner.connect(db, apply_=True)
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1500
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    finally:
        conn.close()
    scanner.BUSY_TIMEOUT[0] = 60000  # restore for the other tests
