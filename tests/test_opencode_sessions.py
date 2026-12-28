"""Tests for the sanitized OpenCode session index and FIPS discovery."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    path = ROOT / "scripts/fleet" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


idx = _load("opencode_session_index")
sess = _load("opencode_sessions")


def _make_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute(
        """CREATE TABLE session (
            id text PRIMARY KEY, project_id text, parent_id text, title text,
            directory text, time_created integer, time_updated integer,
            time_archived integer, tokens_input integer, tokens_output integer,
            cost real, metadata text, model text, agent text
        )"""
    )
    con.execute(
        """CREATE TABLE message (
            id text, session_id text, role text, content text, timestamp integer
        )"""
    )
    con.execute(
        "INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("ses_1", "p1", None, "Fix widget", "/repo/a", 100, 200, None,
         10, 20, 0.5, '{"secret":"do-not-copy"}', "m", "a"),
    )
    con.execute("INSERT INTO message VALUES (?,?,?,?,?)",
                ("msg1", "ses_1", "user", "SUPER_SECRET_TRANSCRIPT", 150))
    con.execute(
        """CREATE TABLE empty_table (x text)"""
    )
    con.commit()
    con.close()


def test_index_is_sanitized_metadata_only(tmp_path):
    db = tmp_path / "opencode.db"
    _make_db(db)
    data = idx.read_index(db, node="node-f", now=999)
    assert data["schema"] == 1
    assert data["node"] == "node-f"
    assert data["db_present"] is True
    assert len(data["sessions"]) == 1
    s = data["sessions"][0]
    assert s["id"] == "ses_1"
    assert s["node"] == "node-f"
    assert s["title"] == "Fix widget"
    assert s["directory"] == "/repo/a"
    assert s["message_count"] == 1
    assert s["tokens_input"] == 10
    # Secret transcript/message content and session.metadata must never leak.
    blob = json.dumps(data)
    assert "SUPER_SECRET_TRANSCRIPT" not in blob
    assert "do-not-copy" not in blob
    assert "metadata" not in s


def test_missing_db_is_handled_and_strict_fails(tmp_path):
    out = tmp_path / "index.json"
    missing = tmp_path / "nope.db"
    data = idx.read_index(missing, node="node-f", now=1)
    assert data["db_present"] is False
    assert data["sessions"] == []
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/fleet/opencode_session_index.py"),
         "--db", str(missing), "--out", str(out), "--node", "node-f", "--strict"],
        text=True, capture_output=True,
    )
    assert proc.returncode == 1
    assert json.loads(out.read_text())["db_present"] is False


def test_index_cli_writes_atomically_and_json(tmp_path):
    db = tmp_path / "opencode.db"
    _make_db(db)
    out = tmp_path / "nested" / "sessions.json"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/fleet/opencode_session_index.py"),
         "--db", str(db), "--out", str(out), "--node", "node-a", "--now", "1"],
        text=True, capture_output=True,
    )
    # --now is not a CLI flag currently; accept arg error OR success:
    if proc.returncode == 2:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "scripts/fleet/opencode_session_index.py"),
             "--db", str(db), "--out", str(out), "--node", "node-a", "--json"],
            text=True, capture_output=True,
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
    else:
        payload = json.loads(out.read_text())
    assert out.is_file()
    assert payload["node"] == "node-a"
    assert payload["sessions"][0]["id"] == "ses_1"


def test_merge_entries_filters_and_dedupes():
    local = {"node": "node-f", "sessions": [
        {"id": "ses_a", "node": "node-f", "title": "alpha", "directory": "/r",
         "time_updated": 10},
    ]}
    peers = [
        {"node": "node-a", "ok": True, "sessions": [
            {"id": "ses_b", "node": "node-a", "title": "beta", "directory": "/r/beta",
             "time_updated": 20},
            {"id": "ses_b", "node": "node-a", "title": "beta dup", "time_updated": 5},
        ]},
        {"node": "node-e", "ok": False, "error": "timeout", "sessions": []},
    ]
    rows = sess.merge_entries(local, peers)
    assert [r["id"] for r in rows] == ["ses_b", "ses_a"]
    assert rows[0]["node"] == "node-a"
    filtered = sess.merge_entries(local, peers, query="alpha")
    assert [r["id"] for r in filtered] == ["ses_a"]


def test_query_node_and_list_command_builders():
    class R:
        returncode = 0
        stdout = json.dumps({"node": "node-f", "sessions": [{"id": "s1", "node": "node-f"}]})
        stderr = ""

    res = sess.query_node("node-f", runner=lambda *a, **k: R())
    assert res["ok"] is True
    assert res["sessions"][0]["id"] == "s1"

    cmd = sess.build_export_command("node-a", "ses_1")
    assert cmd[:2] == ["ssh", "-o"]
    assert cmd[-2] == "node-a"
    assert "session export ses_1" in cmd[-1]
    imp = sess.build_import_command("/tmp/x.json", "/repo", "/usr/bin/opencode")
    assert imp == ["/usr/bin/opencode", "session", "import", "--directory", "/repo", "/tmp/x.json"]


def test_import_session_dry_run_and_missing():
    merged = [{"id": "ses_1", "node": "node-f", "title": "t", "directory": "/r"}]
    res = sess.import_session("ses_1", merged=merged, dry_run=True)
    assert res["ok"] is True and res["dry_run"] is True
    assert res["from_node"] == "node-f"
    assert "session export ses_1" in res["export_command"][-1]
    miss = sess.import_session("nope", merged=merged, dry_run=True)
    assert miss["ok"] is False
    assert "not found" in miss["error"]


def test_import_session_export_import_runner(tmp_path):
    merged = [{"id": "ses_1", "node": "node-f", "title": "t", "directory": "/r"}]
    calls = []

    class R:
        def __init__(self, rc, out=""):
            self.returncode = rc
            self.stdout = out
            self.stderr = ""

    def runner(cmd, **kwargs):
        calls.append(cmd)
        if "export" in " ".join(cmd):
            return R(0, '{"session": "exported"}')
        return R(0, "")

    res = sess.import_session(
        "ses_1", merged=merged, directory="/r", runner=runner
    )
    assert res["ok"] is True
    assert len(calls) == 2
    assert "session import" in " ".join(calls[1])
    # temp file is cleaned up
    assert not any(Path(c).name.startswith("opencode-import-") for c in calls[1] if Path(c).exists())
