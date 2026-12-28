#!/usr/bin/env python3
"""codex_quota_bridge: OpenAI quota + traffic snapshot for the burn viz."""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent / "scripts" / "engine"
spec = importlib.util.spec_from_file_location("codex_quota_bridge",
                                              HERE / "codex_quota_bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def _usage_db(tmp_path, rows):
    p = tmp_path / "zai_usage.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE api_calls (key_name TEXT, ts INTEGER, total_tokens INTEGER)")
    con.executemany("INSERT INTO api_calls VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    return p


def test_traffic_sums_only_the_codex_lane(tmp_path):
    now = int(time.time())
    db = _usage_db(tmp_path, [
        ("openai_codex", now - 100, 50),
        ("openai_codex", now - 200, 22),
        ("deepseek", now - 100, 99999),
        ("openai_codex", now - 20 * 86400, 1000),   # inside 30d, outside 7d
    ])
    tok7, calls7 = bridge._traffic(db, 7 * 86400)
    assert tok7 == 72 and calls7 == 2
    tok30, calls30 = bridge._traffic(db, 30 * 86400)
    assert tok30 == 1072 and calls30 == 3


def test_traffic_missing_db_is_zero(tmp_path):
    assert bridge._traffic(tmp_path / "nope.db", 7 * 86400) == (0, 0)


def test_collect_parses_wham_usage(monkeypatch, tmp_path):
    class FakeHolder:
        def get_token(self):
            return "tok", "acct"

    class FakeResp:
        def read(self):
            return json.dumps({
                "plan_type": "prolite",
                "rate_limit": {"allowed": True, "limit_reached": False,
                               "primary_window": {"used_percent": 37.5,
                                                  "limit_window_seconds": 604800,
                                                  "reset_at": 1791896390}},
            }).encode()

    monkeypatch.setattr(bridge.cl, "default_holder", lambda: FakeHolder())
    monkeypatch.setattr(bridge.urllib.request, "urlopen", lambda req, timeout=None: FakeResp())
    db = _usage_db(tmp_path, [("openai_codex", int(time.time()) - 50, 100)])
    snap = bridge.collect(usage_db=db)
    assert snap["plan_type"] == "prolite"
    assert snap["used_pct"] == 37.5
    assert snap["remaining_pct"] == 62.5
    assert snap["window_seconds"] == 604800
    assert "error" not in snap
    assert snap["tokens_7d"] == 100


def test_collect_records_errors_not_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge.cl, "default_holder",
                        lambda: (_ for _ in ()).throw(RuntimeError("no credential")))
    snap = bridge.collect(usage_db=tmp_path / "none.db")
    assert "error" in snap and "no credential" in snap["error"]


def test_write_snapshot_roundtrip(tmp_path):
    out = tmp_path / "codex_quota.json"
    bridge.write_snapshot({"plan_type": "prolite", "used_pct": 1.0}, path=out)
    assert json.loads(out.read_text())["plan_type"] == "prolite"


def test_alert_needed_threshold():
    assert bridge.alert_needed({"used_pct": 85}) is True
    assert bridge.alert_needed({"used_pct": 80}) is True
    assert bridge.alert_needed({"used_pct": 12}) is False
    assert bridge.alert_needed({}) is False


def test_alert_needed_custom_threshold():
    assert bridge.alert_needed({"used_pct": 50}, 40) is True
    assert bridge.alert_needed({"used_pct": 30}, 40) is False


def test_maybe_alert_never_raises_without_operator_script():
    # No crash even when operator_alert.py is absent or the snapshot is odd.
    bridge._maybe_alert({"used_pct": 99})
    bridge._maybe_alert({})
