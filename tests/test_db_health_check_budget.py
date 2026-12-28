#!/usr/bin/env python3
"""t_495b797b — the nightly integrity check must size its budget to the STORE.

Before this card `scripts/engine/db_health_check.py` (installed as
``~/.hermes/bot/db_health_check.py``, run nightly by ``nightly_sweep.sh``) had a
fixed 10 s live guard and a fixed 600 s snapshot guard, both sized for the 220 MB
manager store of 2026-09. Two failures followed once stores passed ~1 GB:

  * a 1.45 GB store's 306 s quick_check was either truncated at the live guard,
    or (worse) the snapshot timeout was promoted to ``corrupted``, which drives
    quarantine + rebuild — the destructive branch that replaced stores on this
    host twice;
  * nothing recorded that the store had never actually been classified, so the
    condition was invisible.

These tests pin the two halves of the fix: the budget is a function of the
file's own size, and a timeout stays a distinguishable non-verdict.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "scripts" / "engine"
FLEET = ROOT / "scripts" / "fleet"
sys.path.insert(0, str(ENGINE))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


engine = _load("db_health_check_t495", ENGINE / "db_health_check.py")
guard = _load("state_db_health_t495", FLEET / "state_db_health.py")


def _make_db(path: Path, rows: int = 50) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t(x TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)",
                     [(f"row-{i}-{'y' * 80}",) for i in range(rows)])
    conn.commit()
    conn.close()


# Measured with `sqlite3 -readonly file:<db>?mode=ro "PRAGMA quick_check;"`
# (the guard's own path). Every one of these was unclassifiable under the old
# fixed sizing.
MEASURED = [
    ("worker-reviewer-glm 84 MiB", 88_162_304, 1.8),
    ("worker-heavy 181 MiB", 189_796_352, 4.5),
    ("node-f snapshot 3.09 GB", 3_090_116_608, 122.1),
    ("node-f manager 2947 MiB live", 3_090_116_608, 169.3),
    # The 2026-10-10 card measurement: the walk truncated at 45 s.
    ("CobradorWave manager 1.45 GB", 1_556_430_848, 305.9),
]


def test_probe_timeout_scales_with_store_size():
    """The guard is ``max(floor, k x MiB)``, never a fixed constant."""
    for label, size, measured in MEASURED:
        guard_s = engine.probe_timeout_s(size)
        assert guard_s >= measured, (
            f"{label}: guard {guard_s}s < measured {measured}s — this is exactly "
            "the truncation the card is about")
        assert guard_s <= engine.SNAPSHOT_TIMEOUT_S
    guards = [engine.probe_timeout_s(sz) for _, sz, _ in
              sorted(MEASURED, key=lambda r: r[1])]
    assert guards == sorted(guards)
    # Floor for a small store; ceiling for a pathological one.
    assert engine.probe_timeout_s(13 * 1048576) == engine.INTEGRITY_TIMEOUT_S
    assert engine.probe_timeout_s(100 * 1024 ** 3) == engine.SNAPSHOT_TIMEOUT_S
    assert engine.probe_timeout_s(0) == engine.INTEGRITY_TIMEOUT_S


def test_ceiling_covers_the_largest_store_we_have():
    """900 s, not the card's proposed 600.
    600 was sized against the 1.45 GB artifact; the largest store on the fleet
    is 3.09 GB, and 600 s would truncate it by construction."""
    assert engine.SNAPSHOT_TIMEOUT_S >= 900
    # The 3.09 GB store needs 737 s at k=0.25 — above the card's 600 s proposal.
    assert engine.probe_timeout_s(3_090_116_608) == 737
    assert engine.probe_timeout_s(3_090_116_608) > 600, (
        "the card's proposed 600 s ceiling would truncate today's largest store")


def test_k_is_the_same_in_both_integrity_paths():
    """The nightly check and the 15-min guard MUST agree on k.

    They classify the same artifacts on two schedules. If they disagree, one of
    them reports a verdict the other cannot reach for the same file — which is
    how the fleet ended up with six stores reading 'unknown' while the nightly
    job was silently calling another store corrupt.
    """
    assert engine.PROBE_SECONDS_PER_MB == guard.PROBE_SECONDS_PER_MB, (
        f"nightly k={engine.PROBE_SECONDS_PER_MB} vs guard "
        f"k={guard.PROBE_SECONDS_PER_MB} — the two paths disagree on probe cost")
    assert engine.SNAPSHOT_TIMEOUT_S == guard.SNAPSHOT_TIMEOUT_S
    assert engine.INTEGRITY_TIMEOUT_S == guard.MIN_TIMEOUT_S
    policy = json.loads((ROOT / "state" / "fleet" / "state_db_guard.json").read_text())
    assert policy["probe_seconds_per_mb"] == engine.PROBE_SECONDS_PER_MB
    assert policy["probe_max_timeout_s"] == engine.SNAPSHOT_TIMEOUT_S


def test_snapshot_timeout_is_not_corruption_evidence(tmp_path, monkeypatch):
    """A snapshot timeout must stay `timeout` — never `corrupted`.

    `corrupted` drives quarantine + rebuild. Promoting a truncated walk to it is
    what replaced healthy multi-GB stores on this host twice; the old code did
    exactly that ("a static snapshot cannot legitimately still be running").
    """
    db = tmp_path / "manager" / "state.db"
    db.parent.mkdir()
    _make_db(db, rows=4000)

    monkeypatch.setattr(engine, "SNAPSHOT_THRESHOLD_BYTES", 1)  # force snapshot path
    monkeypatch.setattr(engine, "quick_check",
                        lambda path, timeout_s=0: ("timeout", "quick_check exceeded"))
    status, detail, method = engine.classify(db)
    assert method == "snapshot"
    assert status == "timeout", f"snapshot timeout became {status!r} — that rebuilds stores"
    assert status != "corrupted" and status != "ok"


def test_snapshot_check_uses_the_size_derived_guard(tmp_path, monkeypatch):
    """snapshot_check must budget from the SNAPSHOT's size, not a constant."""
    db = tmp_path / "manager" / "state.db"
    db.parent.mkdir()
    _make_db(db, rows=4000)

    seen = {}
    real = engine.quick_check

    def _spy(path, timeout_s=None):
        seen["timeout_s"] = timeout_s
        seen["size"] = Path(path).stat().st_size
        return real(path, timeout_s=timeout_s or 45)

    monkeypatch.setattr(engine, "quick_check", _spy)
    status, _ = engine.snapshot_check(db)
    assert status == "ok"
    assert seen["timeout_s"] == engine.probe_timeout_s(seen["size"])
    # A small fixture still gets the floor, not a 0 s guard.
    assert seen["timeout_s"] >= engine.INTEGRITY_TIMEOUT_S


def test_live_timeout_falls_through_to_snapshot(tmp_path, monkeypatch):
    """A live timeout is not a verdict: the snapshot path gets to decide."""
    db = tmp_path / "worker-base" / "state.db"
    db.parent.mkdir()
    _make_db(db, rows=4000)
    monkeypatch.setattr(engine, "SNAPSHOT_THRESHOLD_BYTES", 10 ** 12)  # stay live
    calls = []

    def _live_timeout(path, timeout_s=None):
        calls.append("live")
        return "timeout", "quick_check exceeded"

    def _snap_ok(path, timeout_s=None):
        calls.append("snapshot")
        return "ok", "quick_check ok"

    monkeypatch.setattr(engine, "quick_check", _live_timeout)
    monkeypatch.setattr(engine, "snapshot_check", _snap_ok)
    status, _, method = engine.classify(db)
    assert calls == ["live", "snapshot"]
    assert (status, method) == ("ok", "timeout-snapshot")


def test_run_pages_and_never_quarantines_an_unclassified_store(tmp_path, monkeypatch):
    """run() must count an unclassifiable store separately, page, and NOT
    quarantine it. Previously the timeout branch did not exist at all: the
    status fell into the `else: failed` bucket and nothing was paged."""
    db = tmp_path / "manager" / "state.db"
    db.parent.mkdir()
    _make_db(db, rows=200)
    monkeypatch.setattr(engine, "find_state_dbs", lambda: [("manager", db)])
    monkeypatch.setattr(engine, "sweep_stale_artifacts", lambda root=None: 0)
    monkeypatch.setattr(engine, "classify",
                        lambda p: ("timeout", "quick_check exceeded 737s", "snapshot"))

    def _no_quarantine(*a, **k):  # pragma: no cover - guard
        raise AssertionError("quarantine() reached on an unproven verdict")

    monkeypatch.setattr(engine, "quarantine", _no_quarantine)
    pages = []
    monkeypatch.setattr(engine, "_page_unclassified",
                        lambda name, size_mb, detail: pages.append((name, detail)) or "posted")

    res = engine.run(check_only=True)
    assert res["unclassified"] == 1
    assert res["corrupted"] == 0 and res["ok"] == 0
    assert res["failed"] == 0, "an unclassifiable store is NOT a failure to run"
    assert pages and pages[0][0] == "manager"


def test_unclassified_is_a_first_class_result_counter():
    """The summary must distinguish `unclassified` from `ok` and `corrupted`."""
    res = engine.RESULTS_DEFAULTS()
    assert res["unclassified"] == 0
    assert res["unknown"] == 0


def test_paging_a_missing_operator_alert_is_not_an_error(monkeypatch):
    """A node without operator_alert.py degrades to 'unavailable'; it must never
    raise out of the check (that would abort the whole nightly sweep)."""
    monkeypatch.setattr(engine, "_operator_alert_path", lambda: None)
    assert engine._page_unclassified("manager", 2947.0, "timeout") == "unavailable"


def test_engine_finds_operator_alert_installed_under_hermes_scripts(tmp_path, monkeypatch):
    """The engine script is installed to ~/.hermes/bot while operator_alert.py
    lives in ~/.hermes/scripts. A sibling-only lookup silently degrades every
    page to a no-op, which is exactly how the 2026-10-20 manager-profile alert
    outage happened."""
    home = tmp_path / "home"
    (home / ".hermes" / "scripts").mkdir(parents=True)
    (home / ".hermes" / "bot").mkdir(parents=True)
    stub = home / ".hermes" / "scripts" / "operator_alert.py"
    stub.write_text("#!/usr/bin/env python3\n")
    monkeypatch.setattr(engine, "HOME", home)
    monkeypatch.setattr(engine, "__file__",
                        str(home / ".hermes" / "bot" / "db_health_check.py"))
    assert engine._operator_alert_path() == stub


def test_engine_operator_alert_path_none_when_nothing_installed(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(engine, "HOME", home)
    monkeypatch.setattr(engine, "__file__", str(tmp_path / "elsewhere" / "db_health_check.py"))
    assert engine._operator_alert_path() is None


def test_engine_page_sends_topic_and_cooldown(tmp_path, monkeypatch):
    """The nightly page must land on the same topic (so it groups with the
    guard's pages) and carry the cooldown that stops a standing condition from
    paging every night."""
    stub = tmp_path / "operator_alert.py"
    stub.write_text(
        "import json, sys\n"
        "a = sys.argv[1:]\n"
        "open(__file__ + '.rec', 'w').write(json.dumps(a))\n"
        "print(json.dumps({'result': 'posted'}))\n")
    monkeypatch.setattr(engine, "_operator_alert_path", lambda: stub)
    assert engine._page_unclassified("manager", 2947.0, "quick_check exceeded") == '{"result": "posted"}'
    argv = json.loads(Path(str(stub) + ".rec").read_text())
    assert argv[argv.index("--topic") + 1] == "state-db-unclassifiable"
    assert argv[argv.index("--cooldown") + 1] == "21600"
    text = argv[argv.index("--text") + 1]
    assert "manager" in text and "UNCLASSIFIED" in text

