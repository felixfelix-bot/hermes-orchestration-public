"""card_hygiene_tripwire: detects duplicate/fan-out card buildup."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import card_hygiene_tripwire as cht  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, title text, status text,
                    idempotency_key text, created_by text);
"""
DUP = "Reconcile stale fork PR plebeian/market#1331 (target master)"


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    rows = [
        ("t_1", DUP, "ready", "", "auto-decomposer"),
        ("t_2", DUP, "ready", "", "auto-decomposer"),
        ("t_3", DUP, "todo", "", "user"),
        ("t_4", "unique card one", "ready", "k1", "user"),
        ("t_5", "unique card two", "ready", "k1", "user"),   # dup idem key
        ("t_6", "done card", "done", "", "user"),            # terminal: ignored
    ]
    for r in rows:
        c.execute("insert into tasks (id,title,status,idempotency_key,created_by)"
                  " values (?,?,?,?,?)", r)
    c.commit()
    c.close()
    return boards


def test_evaluate_counts(tmp_path):
    m = cht.evaluate(_mk(tmp_path))
    assert m["open"] == 5                      # t_6 done excluded
    assert m["dup_title_cards"] == 2           # 3 copies -> 2 excess
    assert m["dup_idem_cards"] == 1            # k1 twice -> 1 excess
    assert m["duplicate_excess"] == 3
    assert m["auto_decomposer"] == 2


def test_alert_threshold(tmp_path):
    m = cht.evaluate(_mk(tmp_path))
    assert cht._alert(m, warn=10) is None      # below
    msg = cht._alert(m, warn=2)
    assert msg and "3 duplicate" in msg


def test_auto_decomposer_churn_metric_and_alert(tmp_path, monkeypatch):
    boards = tmp_path / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    c.execute("insert into tasks values ('d0','x','done','','auto-decomposer')")
    for i in range(9):
        c.execute("insert into tasks values (?,?,?,?,?)",
                  (f"a{i}", "y", "archived", "", "auto-decomposer"))
    c.commit()
    c.close()
    m = cht.evaluate(boards)
    assert m["auto_decomposer_done"] == 1
    assert m["auto_decomposer_archived"] == 9
    assert m["auto_decomposer_churn"] == 0.9
    monkeypatch.setattr(cht, "CHURN_MIN_SAMPLE", 5)
    msg = cht._alert({**m, "duplicate_excess": 0}, warn=100)
    assert msg and "churn" in msg


def test_main_json_and_quiet(tmp_path, monkeypatch, capsys):
    boards = _mk(tmp_path)
    # healthy threshold → no stdout alert (no_agent convention)
    rc = cht.main(["--boards-dir", str(boards), "--warn-dup", "99",
                   "--no-write"])
    assert rc == 0 and capsys.readouterr().out.strip() == ""
    # over threshold → one alert line
    cht.main(["--boards-dir", str(boards), "--warn-dup", "1", "--no-write"])
    assert "card-hygiene:" in capsys.readouterr().out
