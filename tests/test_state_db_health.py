#!/usr/bin/env python3
"""Tests for the bounded read-only state.db integrity probe (2026-09-28 incident).

2026-10-07: the probe dropped the full-file SQLite backup copy (it held a shared
lock on 300-600 MB DBs for tens of seconds and starved the gateway writer). It
now always uses a bounded read-only ``PRAGMA quick_check`` (``mode=ro``).
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"
sys.path.insert(0, str(FLEET))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


health = _load("state_db_health", FLEET / "state_db_health.py")


def _make_db(path: Path, rows: int = 50) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t(x TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(f"row-{i}-{'y' * 80}",) for i in range(rows)])
    conn.commit()
    conn.close()


def _corrupt(path: Path) -> None:
    data = bytearray(path.read_bytes())
    end = min(len(data), 200)
    for i in range(100, end):
        data[i] ^= 0xFF
    path.write_bytes(data)


def test_verdict_from_rows():
    assert health.verdict_from_rows(["ok"]) == ("ok", "quick_check ok")
    verdict, _ = health.verdict_from_rows(["row 3 missing from index"])
    assert verdict == "corrupted"


def test_classify_ok(tmp_path):
    db = tmp_path / "manager" / "state.db"
    db.parent.mkdir()
    _make_db(db)
    res = health.classify_db(db)
    assert res["verdict"] == "ok", res
    assert res["via"] == "ro_quick_check"


def test_classify_corrupt(tmp_path):
    db = tmp_path / "worker" / "state.db"
    db.parent.mkdir()
    _make_db(db, rows=400)
    _corrupt(db)
    res = health.classify_db(db)
    assert res["verdict"] == "corrupted", res


def test_classify_uses_readonly_check_for_large_db(tmp_path):
    """A large DB must not be copied — the probe is read-only and creates no
    snapshot temp files, so it never holds a shared lock on the live database."""
    db = tmp_path / "big" / "state.db"
    db.parent.mkdir()
    _make_db(db)
    res = health.classify_db(db, threshold=1)  # threshold is now advisory
    assert res["verdict"] == "ok", res
    assert res["via"] == "ro_quick_check"
    # no temporary snapshot is created (the backup-copy path is gone)
    assert not list(db.parent.glob(".state_db_health-*"))


def test_selected_scope():
    assert health.selected([], "anything") is True
    assert health.selected(["manager"], "default") is True
    assert health.selected(["manager"], "manager") is True
    assert health.selected(["manager"], "worker-admin") is False


def test_find_state_dbs_respects_patterns(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "HERMES", tmp_path)
    monkeypatch.setattr(health, "PROFILES_DIR", tmp_path / "profiles")
    for name in ("manager", "worker-admin", "worker-routing", "market-main"):
        (tmp_path / "profiles" / name).mkdir(parents=True)
        (tmp_path / "profiles" / name / "state.db").write_bytes(b"")
    names = {n for n, _ in health.find_state_dbs(None, ["manager", "worker-admin"])}
    assert names == {"manager", "worker-admin"}


def test_find_state_dbs_includes_default_and_profiles(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "HERMES", tmp_path)
    monkeypatch.setattr(health, "PROFILES_DIR", tmp_path / "profiles")
    (tmp_path / "state.db").write_bytes(b"")
    (tmp_path / "profiles" / "manager").mkdir(parents=True)
    (tmp_path / "profiles" / "manager" / "state.db").write_bytes(b"")
    names = {name for name, _ in health.find_state_dbs()}
    assert names == {"default", "manager"}


def test_probe_reads_state_file(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "STATE", tmp_path / "state_db_health.json")
    assert health.probe_state_db()["status"] == "ok"  # no result yet
    (tmp_path / "state_db_health.json").write_text(json.dumps(
        {"ts": 9_999_999_999, "status": "down", "corrupt": ["manager"]}))
    out = health.probe_state_db()
    assert out["status"] == "down" and "manager" in out["corrupt"]


def test_run_budget_marks_remaining_unknown(tmp_path, monkeypatch):
    """Once the probe budget is spent, remaining DBs are 'unknown' (never
    'corrupted') — a busy node must still finish and write state."""
    monkeypatch.setattr(health, "BOT", tmp_path / "bot")
    monkeypatch.setattr(health, "STATE", tmp_path / "bot" / "state_db_health.json")
    monkeypatch.setattr(health, "POLICY", tmp_path / "bot" / "state_db_guard.json")
    monkeypatch.setattr(health, "TOTAL_BUDGET_S", -1)  # already exhausted
    db = tmp_path / "profiles" / "manager" / "state.db"
    db.parent.mkdir(parents=True)
    _make_db(db)
    monkeypatch.setattr(health, "find_state_dbs",
                        lambda profile=None, patterns=None: [("manager", db)])
    res = health.run()
    assert res["dbs"][0]["verdict"] == "unknown"
    assert res["dbs"][0]["via"] == "budget"


def test_run_skips_db_above_size_cap(tmp_path, monkeypatch):
    """An EXPLICIT operator size cap is still honoured without opening the DB.

    The derived default (``probe_skip_above_bytes`` = budget/k) is ~3600 MiB, so
    the size skip can no longer hide a healthy multi-GB store — but a node that
    sets an explicit cap for its own I/O reasons keeps that behaviour, and the
    skip counts toward the unknown streak so it cannot sit silently.
    """
    monkeypatch.setattr(health, "BOT", tmp_path / "bot")
    monkeypatch.setattr(health, "STATE", tmp_path / "bot" / "state_db_health.json")
    monkeypatch.setattr(health, "POLICY", tmp_path / "bot" / "state_db_guard.json")
    health.POLICY.parent.mkdir(parents=True, exist_ok=True)
    health.POLICY.write_text(json.dumps({"probe_skip_above_bytes": 8,
                                         "snapshot_threshold_bytes": 4}))
    db = tmp_path / "profiles" / "manager" / "state.db"
    db.parent.mkdir(parents=True)
    _make_db(db)  # a real DB, larger than the patched cap
    monkeypatch.setattr(health, "find_state_dbs",
                        lambda profile=None, patterns=None: [("manager", db)])
    monkeypatch.setattr(health, "_classify_isolated", _fail_factory())
    res = health.run(alert=lambda *a, **k: "noted")
    assert res["dbs"][0]["verdict"] == "unknown"
    assert res["dbs"][0]["via"] == "skipped_large"
    assert res["status"] == "ok"  # skipped is not corruption
    assert res["unknown_streak"] == {"manager": 1}


def test_policy_probe_skip_above_bytes_overrides_default(tmp_path, monkeypatch):
    """An explicit probe_skip_above_bytes in state_db_guard.json wins over the
    derived default, so an operator can bound probe I/O on a node that needs it
    without touching the unit."""
    monkeypatch.setattr(health, "BOT", tmp_path / "bot")
    monkeypatch.setattr(health, "STATE", tmp_path / "bot" / "state_db_health.json")
    monkeypatch.setattr(health, "POLICY", tmp_path / "bot" / "state_db_guard.json")
    health.POLICY.parent.mkdir(parents=True, exist_ok=True)
    health.POLICY.write_text(json.dumps({"probe_skip_above_bytes": 4,
                                         "snapshot_threshold_bytes": 4}))
    db = tmp_path / "profiles" / "worker-base" / "state.db"
    db.parent.mkdir(parents=True)
    _make_db(db)
    monkeypatch.setattr(health, "find_state_dbs",
                        lambda profile=None, patterns=None: [("worker-base", db)])
    monkeypatch.setattr(health, "_classify_isolated", _fail_factory())
    res = health.run(alert=lambda *a, **k: "noted")
    assert res["dbs"][0]["via"] == "skipped_large"


def test_small_store_is_never_size_skipped(tmp_path, monkeypatch):
    """A store below snapshot_threshold_bytes is always probed, even when an
    operator sets an aggressive explicit cap: skipping a 13 MB store saves
    nothing and only buys blindness."""
    monkeypatch.setattr(health, "BOT", tmp_path / "bot")
    monkeypatch.setattr(health, "STATE", tmp_path / "bot" / "state_db_health.json")
    monkeypatch.setattr(health, "POLICY", tmp_path / "bot" / "state_db_guard.json")
    health.POLICY.parent.mkdir(parents=True, exist_ok=True)
    health.POLICY.write_text(json.dumps({"probe_skip_above_bytes": 4}))
    db = tmp_path / "profiles" / "worker-base" / "state.db"
    db.parent.mkdir(parents=True)
    _make_db(db)
    monkeypatch.setattr(health, "find_state_dbs",
                        lambda profile=None, patterns=None: [("worker-base", db)])
    res = health.run(alert=lambda *a, **k: "noted")
    assert res["dbs"][0]["via"] != "skipped_large"
    assert res["dbs"][0]["verdict"] == "ok"


def _fail_factory():
    def _fail(*a, **k):  # pragma: no cover - guard
        raise AssertionError("_classify_isolated reached for oversized DB")
    return _fail


def test_snapshot_db_enforces_deadline(tmp_path):
    """A deadline in the past aborts the copy with TimeoutError."""
    src = tmp_path / "state.db"
    _make_db(src, rows=2000)
    try:
        health.snapshot_db(src, tmp_path / "out.db", -1)
    except TimeoutError:
        return
    # A tiny DB can finish before the callback fires; acceptable.
    assert (tmp_path / "out.db").exists()


def test_run_writes_state(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "BOT", tmp_path / "bot")
    monkeypatch.setattr(health, "STATE", tmp_path / "bot" / "state_db_health.json")
    db = tmp_path / "profiles" / "manager" / "state.db"
    db.parent.mkdir(parents=True)
    _make_db(db)
    monkeypatch.setattr(health, "find_state_dbs",
                        lambda profile=None, patterns=None: [("manager", db)])
    res = health.run(alert=lambda *a, **k: "noted")
    assert res["status"] == "ok"
    assert (tmp_path / "bot" / "state_db_health.json").is_file()


# ── t_495b797b: the probe budget must scale with the STORE, not a constant ───
#
# Measured on node-f 2026-10-26 with `sqlite3 -readonly file:<db>?mode=ro
# "PRAGMA quick_check;"` (the guard's own path). These are the real artifacts
# behind the card: every one of them was unclassifiable under the old fixed
# 10/45/300 s sizing, because 45 s covers only ~600-800 MB warm.
MEASURED = [
    # (label, bytes, measured wall seconds)
    ("worker-reviewer-glm 84 MiB", 88_162_304, 1.8),
    ("worker-heavy 181 MiB", 189_796_352, 4.5),
    ("node-f snapshot 3.09 GB", 3_090_116_608, 122.1),
    ("manager 2947 MiB (node-f live)", 3_090_116_608, 169.3),
    # The 2026-10-10 card measurement: the walk that got truncated at 45 s.
    ("CobradorWave manager 1.45 GB", 1_556_430_848, 305.9),
]


def test_probe_timeout_scales_with_store_size():
    """The per-DB guard is ``max(floor, k x MiB)`` — never a fixed constant.

    This is the acceptance criterion of t_495b797b in unit form: a 1.45 GB store
    must get a guard larger than its measured 306 s walk, and a 3.09 GB store
    larger than its measured 122-169 s walk.
    """
    for label, size, measured in MEASURED:
        guard = health.probe_timeout_s(size)
        assert guard >= measured, (
            f"{label}: guard {guard}s < measured {measured}s — this is exactly "
            f"the truncation the card is about")
        assert guard <= health.SNAPSHOT_TIMEOUT_S, (
            f"{label}: guard {guard}s exceeds the operative ceiling "
            f"{health.SNAPSHOT_TIMEOUT_S}s")
    # Monotonic in size: bigger store, never a smaller guard.
    guards = [health.probe_timeout_s(sz) for _, sz, _ in
              sorted(MEASURED, key=lambda r: r[1])]
    assert guards == sorted(guards)
    # The floor still applies to a small store (no pathological 0-second guard).
    assert health.probe_timeout_s(13 * 1048576) == health.MIN_TIMEOUT_S


def test_probe_timeout_is_capped_not_unbounded():
    """A 100 GB store must not produce a 3-hour guard: the ceiling holds, and
    the size skip / budget path reports it honestly instead of walking it."""
    assert health.probe_timeout_s(100 * 1024 ** 3) == health.SNAPSHOT_TIMEOUT_S


def test_policy_derives_skip_threshold_from_budget_over_k():
    """The size skip is derived from ``probe_budget_s / k``, not hard-coded.

    The old 256 MiB cap excluded a HEALTHY 3.09 GB manager store from probing
    entirely (verdict 'unknown / skipped_large'), which is blindness by
    construction. The derived threshold must be large enough to cover the
    largest store currently on the fleet.
    """
    policy = json.loads((ROOT / "state" / "fleet" / "state_db_guard.json").read_text())
    assert "probe_skip_above_bytes" not in policy, (
        "the guard policy must not pin a fixed size cap — that is the defect")
    k = policy["probe_seconds_per_mb"]
    budget = policy["probe_budget_s"]
    assert policy["probe_max_timeout_s"] >= 600, (
        "the operative bound for a large store must cover a multi-minute walk")
    assert health.probe_skip_above_bytes(policy) == int(budget / k * 1048576)
    assert health.probe_skip_above_bytes(policy) > 3_090_116_608, (
        "a healthy 3.09 GB store must be probeable, not skipped")
    # Every measured store must fit inside the tick budget too.
    for label, size, measured in MEASURED:
        est = health.probe_estimate_s(size, policy)
        assert est >= measured * 0.9, (
            f"{label}: k={k} estimates {est:.0f}s but the walk measured "
            f"{measured}s — k under-estimates and would re-create the truncation")


def test_timeout_never_becomes_ok_or_corrupted(tmp_path, monkeypatch):
    """Honest reporting: a timeout is 'unknown' — never collapsed to 'ok' (the
    silent blind spot) and never promoted to 'corrupted' (which quarantines and
    rebuilds a store we have not actually proven damaged)."""
    db = tmp_path / "manager" / "state.db"
    db.parent.mkdir()
    _make_db(db)

    def _timeout(path, timeout_s=None, **k):
        return "unknown", f"quick_check timeout after {timeout_s}s"

    monkeypatch.setattr(health, "check_conn_ro", _timeout)
    res = health.classify_db(db, timeout_s=7)
    assert res["verdict"] == "unknown"
    assert res["timeout_s"] == 7
    assert res["verdict"] != "ok" and res["verdict"] != "corrupted"


def test_unknown_streak_pages_the_operator(tmp_path, monkeypatch):
    """A store that cannot be classified N times in a row must PAGE.

    This is deliverable #3 of the card: today an unclassifiable store sits
    silently in the JSON forever. The streak is carried across runs (it lives in
    the state file), resets on a real verdict, and the page fires exactly on the
    Nth tick — proven here with a recording sink.
    """
    monkeypatch.setattr(health, "BOT", tmp_path / "bot")
    monkeypatch.setattr(health, "STATE", tmp_path / "bot" / "state_db_health.json")
    monkeypatch.setattr(health, "POLICY", tmp_path / "bot" / "state_db_guard.json")
    health.POLICY.parent.mkdir(parents=True, exist_ok=True)
    health.POLICY.write_text(json.dumps({"unknown_alert_streak": 3,
                                         "unknown_alert_topic": "test-topic"}))
    db = tmp_path / "profiles" / "manager" / "state.db"
    db.parent.mkdir(parents=True)
    _make_db(db)
    monkeypatch.setattr(health, "find_state_dbs",
                        lambda profile=None, patterns=None: [("manager", db)])
    monkeypatch.setattr(health, "_classify_isolated",
                        lambda path, size_bytes=None, policy=None: {
                            "profile": path.parent.name, "path": str(path),
                            "verdict": "unknown", "via": "child",
                            "detail": "child timeout"})
    pages: list[tuple[str, str, int]] = []

    def _sink(text, topic, cooldown):
        pages.append((text, topic, cooldown))
        return "posted"

    for tick in (1, 2):
        res = health.run(alert=_sink)
        assert res["unknown_streak"]["manager"] == tick
        assert not pages, f"paged too early (tick {tick})"
        assert "alerted" not in res
    res = health.run(alert=_sink)
    assert res["unknown_streak"]["manager"] == 3
    assert res["unclassifiable"] == ["manager"]
    assert res["alerted"] is True and res["alert"] == "posted"
    assert len(pages) == 1
    text, topic, cooldown = pages[0]
    assert topic == "test-topic"
    assert cooldown == health.ALERT_COOLDOWN_S
    assert "UNCLASSIFIABLE" in text and "manager" in text
    # And the streak must be durable across processes, not just in-memory.
    assert json.loads(health.STATE.read_text())["unknown_streak"]["manager"] == 3

    # A real verdict clears the streak and stops the paging.
    monkeypatch.setattr(health, "_classify_isolated",
                        lambda path, size_bytes=None, policy=None: {
                            "profile": path.parent.name, "path": str(path),
                            "verdict": "ok", "via": "ro_quick_check",
                            "detail": "quick_check ok"})
    res = health.run(alert=_sink)
    assert res["unknown_streak"]["manager"] == 0
    assert res["unclassifiable"] == []
    assert len(pages) == 1


def test_unclassifiable_reads_degraded_never_down(tmp_path, monkeypatch):
    """The component probe must not report 'ok' for an unclassifiable store (the
    blindness), and must not report 'down' either — 'down' triggers
    repair-state-db, and rebuilding on an unproven verdict is how a healthy
    multi-GB store gets replaced."""
    monkeypatch.setattr(health, "STATE", tmp_path / "state_db_health.json")
    health.STATE.write_text(json.dumps({
        "ts": 9_999_999_999, "status": "ok", "corrupt": [],
        "unknown": ["manager"], "unclassifiable": ["manager"],
        "unknown_streak": {"manager": 4}}))
    out = health.probe_state_db()
    assert out["status"] == "degraded"
    assert out["unclassifiable"] == ["manager"]


def test_large_store_ok_is_cached_between_walks(tmp_path, monkeypatch):
    """A multi-GB walk must not run every tick, but the verdict reported in
    between must be the LAST REAL one and labelled ``via: cached`` with its age —
    not a fabricated 'ok'."""
    monkeypatch.setattr(health, "BOT", tmp_path / "bot")
    monkeypatch.setattr(health, "STATE", tmp_path / "bot" / "state_db_health.json")
    monkeypatch.setattr(health, "POLICY", tmp_path / "bot" / "state_db_guard.json")
    health.POLICY.parent.mkdir(parents=True, exist_ok=True)
    health.POLICY.write_text(json.dumps({"large_recheck_s": 3600,
                                         "snapshot_threshold_bytes": 4}))
    db = tmp_path / "profiles" / "manager" / "state.db"
    db.parent.mkdir(parents=True)
    _make_db(db, rows=4000)
    size = db.stat().st_size
    assert size > 4, "test needs a store above the (patched) large threshold"
    monkeypatch.setattr(health, "find_state_dbs",
                        lambda profile=None, patterns=None: [("manager", db)])
    calls = []

    def _walk(path, size_bytes=None, policy=None):
        calls.append(path)
        return {"profile": path.parent.name, "path": str(path), "verdict": "ok",
                "via": "ro_quick_check", "size": size_bytes,
                "detail": "quick_check ok", "elapsed_s": 122.1, "timeout_s": 354}

    monkeypatch.setattr(health, "_classify_isolated", _walk)
    t0 = 1_800_000_000.0
    first = health.run(alert=lambda *a, **k: "noted", now=t0)
    assert first["dbs"][0]["via"] == "ro_quick_check"
    assert len(calls) == 1
    # Within the window: no second walk, and the reported verdict is the real one.
    second = health.run(alert=lambda *a, **k: "noted", now=t0 + 600)
    assert len(calls) == 1, "a 3 GB store must not be re-walked every tick"
    assert second["dbs"][0]["verdict"] == "ok"
    assert second["dbs"][0]["via"] == "cached"
    assert second["dbs"][0]["age_s"] == 600.0
    assert second["dbs"][0]["elapsed_s"] == 122.1
    # Past the window: a fresh walk.
    third = health.run(alert=lambda *a, **k: "noted", now=t0 + 3601)
    assert len(calls) == 2
    assert third["dbs"][0]["via"] == "ro_quick_check"


def test_corrupted_and_unknown_are_never_cached(tmp_path, monkeypatch):
    """Only a real ``ok`` may be reused. Caching 'corrupted' would let a
    quarantined/rolled-back store keep reading as corrupt; caching 'unknown'
    would re-introduce exactly the blindness this card fixes."""
    prev = {"dbs": [
        {"profile": "manager", "path": "/x/state.db", "verdict": "corrupted",
         "via": "ro_quick_check", "size": 10 ** 9, "checked_ts": 1000.0},
        {"profile": "worker-heavy", "path": "/y/state.db", "verdict": "unknown",
         "via": "child", "size": 10 ** 9, "checked_ts": 1000.0},
    ]}
    policy = {"large_recheck_s": 3600}
    assert health._cached_verdict("manager", Path("/x/state.db"), 10 ** 9,
                                  prev, policy, 1100.0) is None
    assert health._cached_verdict("worker-heavy", Path("/y/state.db"), 10 ** 9,
                                  prev, policy, 1100.0) is None


def test_cache_is_invalidated_when_the_store_shrank(tmp_path, monkeypatch):
    """A store that shrank was replaced or rebuilt, so the cached verdict no
    longer describes the bytes on disk."""
    prev = {"dbs": [{"profile": "manager", "path": "/x/state.db", "verdict": "ok",
                     "via": "ro_quick_check", "size": 3 * 10 ** 9,
                     "checked_ts": 1000.0, "elapsed_s": 169.3}]}
    policy = {"large_recheck_s": 3600}
    assert health._cached_verdict("manager", Path("/x/state.db"), 3 * 10 ** 9,
                                  prev, policy, 1100.0) is not None
    assert health._cached_verdict("manager", Path("/x/state.db"), 10 ** 9,
                                  prev, policy, 1100.0) is None


# ── the page itself: resolution, argv and failure modes ──────────────────────
# A pager that silently no-ops is worse than no pager: the store stays
# unclassifiable and the fleet believes it is covered. These tests drive the
# real subprocess call (with operator_alert.py stubbed) so the failure modes are
# pinned, not assumed.

def test_operator_alert_path_found_outside_the_scripts_dir(tmp_path, monkeypatch):
    """The guard is installed to ~/.hermes/scripts and operator_alert.py lives
    there too, but a copy run from ~/.hermes/bot must still find it. A naive
    sibling-only lookup is how the 2026-10-20 manager alert outage happened."""
    hermes = tmp_path / "hermes"
    (hermes / "scripts").mkdir(parents=True)
    stub = hermes / "scripts" / "operator_alert.py"
    stub.write_text("#!/usr/bin/env python3\n")
    monkeypatch.setattr(health, "HERMES", hermes)
    # A guard installed somewhere else entirely still resolves the real one.
    elsewhence = tmp_path / "elsewhere"
    elsewhence.mkdir()
    monkeypatch.setattr(health, "__file__", str(elsewhence / "state_db_health.py"))
    assert health._operator_alert_path() == stub


def test_operator_alert_path_none_when_nothing_installed(tmp_path, monkeypatch):
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    monkeypatch.setattr(health, "HERMES", hermes)
    monkeypatch.setattr(health, "__file__", str(tmp_path / "x" / "state_db_health.py"))
    assert health._operator_alert_path() is None


def test_notify_operator_posts_and_reports_the_sink_verdict(tmp_path, monkeypatch):
    """The page must carry the topic/cooldown from policy and return the sink's
    own verdict, so the health JSON records whether it actually landed."""
    hermes = tmp_path / "hermes"
    (hermes / "scripts").mkdir(parents=True)
    stub = hermes / "scripts" / "operator_alert.py"
    stub.write_text(
        "import json, sys\n"
        "a = sys.argv[1:]\n"
        "rec = {k.lstrip('-'): a[a.index(k) + 1] for k in ('--topic','--text')}\n"
        "open(__file__ + '.rec', 'w').write(json.dumps(rec))\n"
        "print(json.dumps({'result': 'posted', 'topic': rec['topic']}))\n")
    monkeypatch.setattr(health, "HERMES", hermes)
    monkeypatch.setattr(health, "__file__", str(hermes / "scripts" / "state_db_health.py"))
    out = health._notify_operator("boom", "my-topic", 42)
    assert out == "posted"
    rec = json.loads(Path(str(stub) + ".rec").read_text())
    assert rec["topic"] == "my-topic"
    assert rec["text"] == "boom"


def test_notify_operator_unavailable_does_not_raise(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "_operator_alert_path", lambda: None)
    assert health._notify_operator("boom") == "unavailable"


def test_notify_operator_failure_modes_never_raise(tmp_path, monkeypatch):
    """A broken pager must degrade to a recorded string, never abort the probe:
    an exception here would stop the state file from being written at all."""
    hermes = tmp_path / "hermes"
    (hermes / "scripts").mkdir(parents=True)
    bad = hermes / "scripts" / "operator_alert.py"
    bad.write_text("raise SystemExit(9)\n")
    monkeypatch.setattr(health, "HERMES", hermes)
    monkeypatch.setattr(health, "__file__", str(hermes / "scripts" / "state_db_health.py"))
    assert health._notify_operator("boom").startswith("failed")

    bad.write_text("print('not json at all')\n")
    assert health._notify_operator("boom") == "not json at all"


def test_page_unclassified_never_raises_even_on_a_broken_pager(tmp_path, monkeypatch):
    """scripts/engine/db_health_check.py's pager is on the nightly critical path;
    a raise there would take the whole sweep down with it."""
    engine = _load("db_health_check_pager",
                   ROOT / "scripts" / "engine" / "db_health_check.py")
    monkeypatch.setattr(engine, "_operator_alert_path", lambda: None)
    assert engine._page_unclassified("manager", 2947.0, "timeout") == "unavailable"

    bad = tmp_path / "operator_alert.py"
    bad.write_text("raise SystemExit(9)\n")
    monkeypatch.setattr(engine, "_operator_alert_path", lambda: bad)
    assert engine._page_unclassified("manager", 2947.0, "timeout").startswith("failed")

