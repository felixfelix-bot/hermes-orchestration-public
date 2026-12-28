"""decompose_guard: enable auto-decompose only when eligible triage work exists."""
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
import decompose_guard as dg  # noqa: E402

MULTI_TITLE = "Implement lane health states, backoff, and admission gating"
MULTI_BODY = "- map health states\n- add cooldown\n- wire admission\n"
SCHEMA = """
create table tasks (id text primary key, title text, body text, status text,
                    consecutive_failures integer default 0);
create table task_events (id integer primary key autoincrement, task_id text,
                          kind text, payload text, created_at integer);
create table task_links (parent_id text not null, child_id text not null,
                         primary key (parent_id, child_id));
"""


def _mk(tmp, *, eligible):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True, exist_ok=True)
    db = boards / "b" / "kanban.db"
    if db.exists():
        db.unlink()
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    if eligible:
        # the guard now requires opt-in (DECOMPOSE_GUARD_OPT_IN_ONLY default 1);
        # mark the eligible fixture card so it opts in.
        c.execute("insert into tasks values ('t_e',?,?,'triage',0)",
                  ("#decompose " + MULTI_TITLE, MULTI_BODY))
    c.execute("insert into tasks values ('t_s','Bump the ollama pin','','triage',0)")
    c.commit()
    c.close()
    return boards


def _run(tmp, monkeypatch, *, eligible, healthy=True, over=None,
         churn=None, have_elig=True):
    boards = _mk(tmp, eligible=eligible)
    monkeypatch.setattr(dg, "BOARDS", boards)
    monkeypatch.setattr(dg, "_recent_run", lambda: healthy)
    monkeypatch.setattr(dg, "_dec_24h", lambda: dict(over or {}))
    monkeypatch.setattr(dg, "_churn", lambda: dict(churn or {}))
    monkeypatch.setattr(dg, "_alert_transition", lambda *a, **k: None)
    calls = {}
    monkeypatch.setattr(dg, "_set_configs",
                        lambda en: calls.__setitem__("enable", en) or 0)
    if not have_elig:
        monkeypatch.setattr(dg, "_elig", None)
    dg.main()
    return calls["enable"]


def test_enables_when_eligible_work_present(tmp_path, monkeypatch):
    assert _run(tmp_path, monkeypatch, eligible=True) is True


def test_stays_off_when_no_eligible_work(tmp_path, monkeypatch):
    # only a single-deliverable triage card → free pre-gate says no
    assert _run(tmp_path, monkeypatch, eligible=False) is False


def test_stays_off_when_unhealthy(tmp_path, monkeypatch):
    assert _run(tmp_path, monkeypatch, eligible=True, healthy=False) is False


def test_fail_open_when_pregate_unavailable(tmp_path, monkeypatch):
    # pre-gate import missing → prior behaviour (healthy + under cap)
    assert _run(tmp_path, monkeypatch, eligible=False, have_elig=False) is True
    assert _run(tmp_path, monkeypatch, eligible=False, have_elig=False,
                healthy=False) is False


def test_ensure_policy_keys_idempotent(tmp_path, monkeypatch):
    f = tmp_path / "config.yaml"
    f.write_text("kanban:\n  auto_decompose: false\n  auto_decompose_per_tick: 3\n")
    monkeypatch.setattr(dg, "CONFIGS", [f])
    assert dg._ensure_policy_keys() == 1
    s = f.read_text()
    assert "auto_decompose_opt_in_only: true" in s
    assert "decompose_require_multi_deliverable: true" in s
    assert "decompose_max_recon_children: 0" in s
    assert "decompose_opt_in_created_by:" in s and "- manager" in s
    # idempotent: a second pass changes nothing and adds no duplicate keys
    assert dg._ensure_policy_keys() == 0
    assert s.count("auto_decompose_opt_in_only") == 1


def test_over_churn_flags_mostly_archived():
    assert dg._over_churn({"b": (1, 9)}) == {"b": 0.9}
    assert dg._over_churn({"b": (9, 1)}) == {}
    assert dg._over_churn({"b": (1, 2)}) == {}  # below min sample


def test_stays_off_when_churn_over(tmp_path, monkeypatch):
    # eligible work + healthy, but the board's decomposer output is 90%
    # archived → keep it off.
    assert _run(tmp_path, monkeypatch, eligible=True,
                churn={"b": (1, 9)}) is False


def test_stays_off_when_fleet_cap_exceeded(tmp_path, monkeypatch):
    monkeypatch.setattr(dg, "MAX_PER_FLEET_24H", 5)
    assert _run(tmp_path, monkeypatch, eligible=True,
                over={"b": 2, "c": 2, "d": 2}) is False
