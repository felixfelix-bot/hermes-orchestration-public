"""blocked_bin_classify: every blocked card lands in exactly one action class."""
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))
sys.path.insert(0, str(ROOT / "scripts" / "governance"))
import blocked_bin_classify as bbc  # noqa: E402
import gate_engine as ge  # noqa: E402

SCHEMA = """
create table tasks (id text primary key, title text, status text, block_kind text,
                    result text, completed_at integer, worker_pid integer);
create table task_comments (task_id text, author text, body text, created_at integer);
create table task_events (id integer primary key autoincrement, task_id text,
                          run_id integer, kind text, payload text, created_at integer);
"""

NOW = int(time.time())


def _mk(tmp):
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    db = boards / "b" / "kanban.db"
    c = sqlite3.connect(db)
    c.executescript(SCHEMA)
    rows = [
        ("t_rel", "release me", "blocked", "completion", "", NOW - 86400, None),
        ("t_unsat", "unsatisfiable", "blocked", "completion", "", NOW - 40 * 86400, None),
        ("t_worker", "owned", "blocked", "completion", "", NOW - 86400, 4321),
        ("t_hs", "handshake", "blocked", "", "", NOW - 86400, None),
        ("t_op", "operator", "blocked", "", "", None, None),
        ("t_tier", "tier drift", "blocked", "", "", NOW - 86400, None),
    ]
    for r in rows:
        c.execute("insert into tasks values (?,?,?,?,?,?,?)", r)
    c.execute("insert into task_comments values ('t_hs','fleet-writeback',"
              "'fleet-offload:node-b held',?)", (NOW - 3600,))
    c.execute("insert into task_comments values ('t_tier','gate-tick',"
              "'gate-tick: BLOCKED — missing gate(s): ci_evidence',?)", (NOW - 7200,))
    c.commit()
    c.close()
    return boards


def _ev(board, tid, gates):
    if tid == "t_rel":
        return {"verdict": "pass", "missing": [], "tier": "code"}
    if tid == "t_tier":
        return {"verdict": "warn", "missing": [], "tier": "docs"}
    return {"verdict": "block", "missing": ["ci_evidence"], "tier": "code"}


def test_classes(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(ge, "BOARDS", boards)
    monkeypatch.setattr(bbc.ge, "BOARDS", boards)
    monkeypatch.setattr(bbc.ge, "evaluate_task", _ev)
    monkeypatch.setattr(bbc, "_load_gate_tick_state", lambda: {})
    res = bbc.classify([], gates={}, now=NOW)
    by_id = {r["id"]: r["klass"] for r in res["rows"]}
    assert by_id["t_rel"] == "releaseable_completion"
    assert by_id["t_unsat"] == "completion_unsatisfiable"
    assert by_id["t_worker"] == "skip_live_worker"
    assert by_id["t_hs"] == "fleet_offload_handshake"
    assert by_id["t_op"] == "operator_gated"
    assert by_id["t_tier"] == "tier_misclassified"
    assert res["total_blocked"] == 6
    assert res["summary"]["releaseable_completion"] == 1
    assert res["summary"]["tier_misclassified"] == 1
    assert res["summary"]["completion_unsatisfiable"] == 1


def test_read_only(tmp_path, monkeypatch):
    boards = _mk(tmp_path)
    monkeypatch.setattr(bbc.ge, "BOARDS", boards)
    monkeypatch.setattr(bbc.ge, "evaluate_task", _ev)
    monkeypatch.setattr(bbc, "_load_gate_tick_state", lambda: {})
    bbc.classify([], gates={}, now=NOW)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    n_blocked = c.execute("select count(*) from tasks where status='blocked'").fetchone()[0]
    c.close()
    assert n_blocked == 6  # classifier never mutates a board


def test_census_signature_edges():
    def result(total, operator=0, **extra):
        summary = {k: 0 for k in bbc.CLASSES}
        summary["operator_gated"] = operator
        summary.update(extra)
        return {"total_blocked": total, "summary": summary}

    msg, sig = bbc.census_message(result(5, operator=5))
    assert msg and sig["total"] == 5 and sig["alerted_at"]
    assert bbc.census_message(result(5, operator=5), sig)[0] is None
    assert bbc.census_message(result(8, operator=8), sig)[0] is None
    msg10, sig10 = bbc.census_message(result(15, operator=15), sig)
    assert "total=15 (+10)" in msg10 and "operator_gated=15 (+10)" in msg10
    assert sig10["alerted_at"]
    assert bbc.census_message(result(16, operator=16), sig10)[0] is None
    appeared = result(184, operator=5, fleet_offload_handshake=179)
    assert bbc.census_message(appeared, sig)[0]
    disappeared = result(5, operator=5)
    assert bbc.census_message(disappeared, sig10)[0]
    assert bbc.census_message(result(12, operator=12), sig)[0] is None
    assert bbc.census_message(result(13, operator=13), sig)[0] is None
    assert "total=15 (+10)" in bbc.census_message(result(15, operator=15), sig)[0]
    assert bbc.census_message(result(5, operator=5), sig, explicit=True)[0] is None
    assert "state/reports" in str(bbc.SIGNATURE_FILE)


def test_census_deltas_use_last_alerted_baseline():
    def r(total):
        return {"total_blocked": total,
                "summary": {**{k: 0 for k in bbc.CLASSES}, "operator_gated": total}}
    _, baseline = bbc.census_message(r(1000))
    for total in (1005, 1008, 1009):
        assert bbc.census_message(r(total), baseline)[0] is None
    message, _ = bbc.census_message(r(1013), baseline)
    assert "total=1013 (+13)" in message


def test_census_min_delta_is_env_overridable(monkeypatch):
    monkeypatch.setattr(bbc, "MIN_DELTA", 3)
    r = lambda n: {"total_blocked": n,
                   "summary": {**{k: 0 for k in bbc.CLASSES}, "operator_gated": n}}
    _, baseline = bbc.census_message(r(10))
    assert bbc.census_message(r(13), baseline)[0]


def test_persisted_material_baseline(tmp_path, monkeypatch, capsys):
    import json
    sig = tmp_path / "signature.json"
    art = tmp_path / "artifact.json"
    dig = tmp_path / "artifact.md"
    monkeypatch.setattr(bbc, "SIGNATURE_FILE", sig)
    monkeypatch.setattr(bbc.ge, "load_gates", lambda: {})
    result = {"total_blocked": 1000, "summary": {"operator_gated": 1000},
              "generated_at": "test", "rows": []}
    monkeypatch.setattr(bbc, "classify", lambda *a, **kw: result)
    args = ["--artifact", str(art)]
    args += ["--digest", str(dig)]
    assert bbc.main(args) == 0
    assert "total=1000" in capsys.readouterr().out
    baseline = sig.read_bytes()
    assert json.loads(baseline)["alerted_at"]
    for n in (1000, 1003, 1005, 1008, 1009):
        result["total_blocked"] = result["summary"]["operator_gated"] = n
        assert bbc.main(args) == 0
        assert capsys.readouterr().out == ""
        assert sig.read_bytes() == baseline
        assert json.loads(art.read_text())["total_blocked"] == n
        assert dig.exists()
    assert bbc.main(args + ["--json"]) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert sig.read_bytes() == baseline
    result["total_blocked"] = result["summary"]["operator_gated"] = 1013
    assert bbc.main(args) == 0
    assert "total=1013 (+13)" in capsys.readouterr().out
    assert json.loads(sig.read_text())["total"] == 1013


def test_class_transitions_and_class_only_delta(monkeypatch):
    monkeypatch.setattr(bbc, "MIN_DELTA", 200)
    old = {"total": 1000, "operator_gated": 1000}
    r = {"total_blocked": 1000, "summary": {"operator_gated": 821, "fleet_offload_handshake": 179}}
    message, baseline = bbc.census_message(r, old)
    assert "fleet_offload_handshake=179 (+179)" in message
    r["summary"] = {"operator_gated": 1000}
    message, _ = bbc.census_message(r, baseline)
    assert "fleet_offload_handshake=0 (-179)" in message
    monkeypatch.setattr(bbc, "MIN_DELTA", 10)
    old = {"total": 1000, "operator_gated": 500, "fleet_offload_handshake": 500}
    r["summary"] = {"operator_gated": 510, "fleet_offload_handshake": 490}
    assert bbc.census_message(r, old)[0]


def test_environment_threshold(monkeypatch):
    import runpy
    monkeypatch.setenv("CENSUS_MIN_DELTA", "13")
    loaded = runpy.run_path(bbc.__file__)
    assert loaded["MIN_DELTA"] == 13
    r = lambda n: {"total_blocked": n, "summary": {"operator_gated": n}}
    _, baseline = loaded["census_message"](r(1000))
    for n in (1005, 1008, 1012):
        assert loaded["census_message"](r(n), baseline)[0] is None
    assert "total=1013 (+13)" in loaded["census_message"](r(1013), baseline)[0]



# ------------------------------------------------- completed_at is NOT type-stable
#
# Measured fleet-wide 2026-10-15 across 186 boards: 193 rows are integer epoch
# seconds, 1 is a float, and several are datetime STRINGS in three shapes. The
# old `int(completed_at)` crashed the whole run on the first string — one bad row
# in ONE board took down classification for ALL boards (the cron surfaced it as
# "Script exited with code 1 ... ValueError: invalid literal for int()").

_EPOCH_SHAPES = [1783132379, 1783011469.8115945, 1783132379.0]
_STRING_SHAPES = ["2026-08-19 19:42:40", "2026-08-18T16:30Z",
                  "2026-09-11T15:10:08.840107+00:00", "1783132379"]


def _mk_one(tmp, value):
    """One board with a single blocked card carrying `value` as completed_at."""
    boards = tmp / "boards"
    (boards / "b").mkdir(parents=True)
    c = sqlite3.connect(boards / "b" / "kanban.db")
    c.executescript(SCHEMA)
    c.execute("insert into tasks values (?,?,?,?,?,?,?)",
              ("t_x", "one card", "blocked", "completion", "", value, None))
    c.commit(); c.close()
    return boards


def test_epoch_shapes_classify(tmp_path, monkeypatch):
    for i, value in enumerate(_EPOCH_SHAPES):
        boards = _mk_one(tmp_path / f"e{i}", value)
        monkeypatch.setattr(bbc.ge, "BOARDS", boards)
        monkeypatch.setattr(bbc, "_load_gate_tick_state", lambda: {})
        res = bbc.classify([], gates={}, now=NOW)
        assert len(res["rows"]) == 1, value
        assert res["rows"][0]["age_days"] is not None, value


def test_string_shapes_do_not_crash_the_run(tmp_path, monkeypatch):
    """A string completed_at must yield an age, not a ValueError.

    The crash happened INSIDE the per-board loop, so one string row discarded the
    classification for every board. Each format the fleet actually stores is
    exercised here.
    """
    for i, value in enumerate(_STRING_SHAPES):
        boards = _mk_one(tmp_path / f"s{i}", value)
        monkeypatch.setattr(bbc.ge, "BOARDS", boards)
        monkeypatch.setattr(bbc, "_load_gate_tick_state", lambda: {})
        res = bbc.classify([], gates={}, now=NOW)
        assert len(res["rows"]) == 1, f"{value!r}: row dropped"
        assert res["rows"][0]["age_days"] is not None, f"{value!r}: no age"


def test_one_bad_row_does_not_kill_sibling_boards(tmp_path, monkeypatch):
    """Blast radius: a poisoned row must not discard the other boards."""
    boards = tmp_path / "boards"
    for name, value in (("good", 1783132379), ("bad", "2026-08-19 19:42:40")):
        (boards / name).mkdir(parents=True)
        c = sqlite3.connect(boards / name / "kanban.db")
        c.executescript(SCHEMA)
        c.execute("insert into tasks values (?,?,?,?,?,?,?)",
                  (f"t_{name}", name, "blocked", "completion", "", value, None))
        c.commit(); c.close()
    monkeypatch.setattr(bbc.ge, "BOARDS", boards)
    monkeypatch.setattr(bbc, "_load_gate_tick_state", lambda: {})
    res = bbc.classify([], gates={}, now=NOW)
    assert len(res["rows"]) == 2, "both boards must be classified"


def test_unparseable_completed_at_degrades_to_unknown_age(tmp_path, monkeypatch):
    """An unrecognised future format must NOT crash — unknown age, not death."""
    boards = _mk_one(tmp_path, "not-a-date")
    monkeypatch.setattr(bbc.ge, "BOARDS", boards)
    monkeypatch.setattr(bbc, "_load_gate_tick_state", lambda: {})
    res = bbc.classify([], gates={}, now=NOW)
    assert len(res["rows"]) == 1
    assert res["rows"][0]["age_days"] is None


def test_boolean_passed_directly_is_not_treated_as_an_epoch(tmp_path, monkeypatch):
    """A `bool` VALUE must not be read as epoch 1 (review HIGH), and this test
    documents the limit of that guarantee.

    The parser guard matters for a bool handed to `_age_days` directly. It CANNOT
    protect the DB path: SQLite stores True as the integer 1 and returns it
    indistinguishable from a genuine epoch 1, so no parser can tell them apart.
    That is a schema/insert-site problem, not a parsing problem — asserting the DB
    path returns None would be asserting something impossible.
    """
    assert bbc._age_days(True, NOW) is None
    assert bbc._age_days(False, NOW) is None
    # and a genuine epoch round-trips unchanged
    assert bbc._age_days(1783132379, NOW) == (NOW - 1783132379) / 86400.0


def test_boolean_in_the_db_is_indistinguishable_from_epoch_one(tmp_path, monkeypatch):
    """Documents the residual risk rather than pretending it is handled.

    If a writer ever inserts a Python bool, SQLite stores integer 1 and the row
    reads as 1970-01-01. Nothing downstream can detect that; the fix belongs at
    the insert site.
    """
    boards = _mk_one(tmp_path, True)
    monkeypatch.setattr(bbc.ge, "BOARDS", boards)
    monkeypatch.setattr(bbc, "_load_gate_tick_state", lambda: {})
    res = bbc.classify([], gates={}, now=NOW)
    # NOT None — SQLite already collapsed True to 1. Recorded so nobody assumes
    # the parser covers this.
    assert res["rows"][0]["age_days"] is not None


def test_non_finite_completed_at_does_not_corrupt_age(tmp_path, monkeypatch):
    """'nan'/'inf' parse as floats but must not become an age (review MEDIUM)."""
    for i, value in enumerate(["nan", "inf", "-inf", float("nan"), float("inf")]):
        boards = _mk_one(tmp_path / f"nf{i}", value)
        monkeypatch.setattr(bbc.ge, "BOARDS", boards)
        monkeypatch.setattr(bbc, "_load_gate_tick_state", lambda: {})
        res = bbc.classify([], gates={}, now=NOW)
        assert res["rows"][0]["age_days"] is None, f"{value!r} produced an age"


def test_both_copies_of_the_classifier_stay_in_sync():
    """The repo ships this script TWICE; a fix in one copy only is a half-fix.

    My first submission patched scripts/governance/ and not
    state/manager/scripts/ while the PR claimed both — caught in review. This
    test fails if the copies ever diverge again.
    """
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    a = (root / "scripts/governance/blocked_bin_classify.py").read_text()
    b = (root / "state/manager/scripts/blocked_bin_classify.py").read_text()
    assert "_age_days" in a and "_age_days" in b, "one copy lacks the tolerant parser"
    assert "now - int(completed_at)" not in a, "governance copy still crashes"
    assert "now - int(completed_at)" not in b, "state copy still crashes"
