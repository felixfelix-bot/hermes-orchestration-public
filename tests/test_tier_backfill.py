"""tier_backfill: flag empty-result blocked code cards; board_tiers is operator-driven."""
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import tier_backfill as tb  # noqa: E402
import gate_engine as ge  # noqa: E402

SCHEMA = "create table tasks (id text primary key, title text, status text, result text);"

SPEC = {"version": 1, "default_tier": "code",
        "tiers": {"code": {"enforce": "block", "require": []},
                  "recon": {"enforce": "advisory", "require": []}},
        "tag_tiers": {"recon": "recon"},
        "board_tiers": {}}


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    db = boards / "b" / "kanban.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    c.execute("insert into tasks values ('t1','empty result','blocked','')")
    c.execute("insert into tasks values ('t2','has result','blocked','done thing')")
    c.commit()
    c.close()
    return boards


def test_scan_flags_empty_result(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(tb.ge, "BOARDS", boards)
    rows = tb.scan([], SPEC)
    assert [r["id"] for r in rows] == ["t1"]
    assert rows[0]["board"] == "b"


def test_apply_board_tiers_idempotent(tmp_path):
    gates = tmp_path / "gates.json"
    gates.write_text(json.dumps(SPEC))
    changed = tb.apply_board_tiers(["house-keeping=recon"], gates_path=gates)
    assert changed == {"house-keeping": "recon"}
    spec = json.loads(gates.read_text())
    assert spec["board_tiers"]["house-keeping"] == "recon"
    again = tb.apply_board_tiers(["house-keeping=recon"], gates_path=gates)
    assert again == {}
