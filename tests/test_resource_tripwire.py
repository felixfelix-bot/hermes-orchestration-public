#!/usr/bin/env python3
"""Unit tests for scripts/fleet/resource_tripwire.py (the 09-30 / 10-06
resource-exhaustion preconditions)."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RT_PATH = Path(os.environ.get("RT_PATH", HERE.parent / "scripts" / "fleet" / "resource_tripwire.py"))


def _load():
    spec = importlib.util.spec_from_file_location("resource_tripwire_under_test", RT_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rt = _load()


def test_healthy_facts_have_no_findings():
    facts = {
        "disk_used_pct": 40.0,
        "inode_used_pct": 20.0,
        "load_per_cpu": 0.4,
        "swap_used_pct": 5.0,
        "fleet_lkg_count": 24,
        "kanban_loose_objects": 100,
        "state_db_header_ok": True,
        "state_db_journal_mode": "wal",
    }
    assert rt.evaluate(facts) == []


def test_disk_warn_has_headroom_below_critical():
    # 2026-10-07: warn moved 90 -> 85 so there is time to act before the gateway
    # fails its own writes (which happened at 96%).
    assert rt.evaluate({"disk_used_pct": 87.0})[0]["severity"] == "warn"
    assert rt.evaluate({"disk_used_pct": 84.0}) == []


def test_inode_exhaustion_node-g_is_critical():
    # node-g on 2026-10-06: 100% inodes while disk was only 69%.
    facts = {"disk_used_pct": 69.0, "inode_used_pct": 100.0}
    findings = rt.evaluate(facts)
    sevs = {f["key"]: f["severity"] for f in findings}
    assert sevs.get("inode_used_pct") == "critical"
    assert "disk_used_pct" not in sevs


def test_lkg_leak_warn_and_critical():
    assert rt.evaluate({"fleet_lkg_count": 500})[0]["severity"] == "warn"
    assert rt.evaluate({"fleet_lkg_count": 12383})[0]["severity"] == "critical"


def test_loose_objects_warn_and_critical():
    assert rt.evaluate({"kanban_loose_objects": 200_000})[0]["severity"] == "warn"
    assert rt.evaluate({"kanban_loose_objects": 4_445_078})[0]["severity"] == "critical"


def test_malformed_state_db_is_critical():
    findings = rt.evaluate({"state_db_header_ok": False})
    assert any(f["key"] == "state_db_header" and f["severity"] == "critical" for f in findings)


def test_delete_journal_mode_warns():
    findings = rt.evaluate({"state_db_journal_mode": "delete"})
    assert any(f["key"] == "state_db_journal_mode" and f["severity"] == "warn" for f in findings)


def test_stale_gc_pid_and_rebase_warn():
    findings = rt.evaluate({"kanban_gc_pid": True, "kanban_rebase_in_progress": True})
    keys = {f["key"] for f in findings}
    assert "kanban_gc_pid" in keys and "kanban_rebase" in keys


def test_quiet_suppresses_ok(monkeypatch, capsys):
    mod = _load()
    monkeypatch.setattr(mod, "collect", lambda *a, **k: {"disk_used_pct": 1.0, "inode_used_pct": 1.0})
    monkeypatch.setattr(mod, "_write", lambda payload: None)
    assert mod.main(["--quiet"]) == 0
    assert capsys.readouterr().out.strip() == ""


def test_quiet_still_prints_findings(monkeypatch, capsys):
    mod = _load()
    monkeypatch.setattr(mod, "collect", lambda *a, **k: {"inode_used_pct": 100.0})
    monkeypatch.setattr(mod, "_write", lambda payload: None)
    assert mod.main(["--quiet"]) == 0
    assert "inode used" in capsys.readouterr().out


def test_alert_no_findings_is_noop():
    mod = _load()
    mod._alert([], "host")  # must not raise


def test_alert_with_findings_never_raises():
    mod = _load()
    mod._alert([{"severity": "critical", "key": "inode_used_pct", "message": "inode used 100%"}], "host")


def test_collect_against_temp_tree(tmp_path):
    hermes = tmp_path / ".hermes"
    (hermes / "bot" / "fleet_lkg").mkdir(parents=True)
    for i in range(5):
        (hermes / "bot" / "fleet_lkg" / f"2026010{i}T000000Z").mkdir()
    prof = hermes / "profiles" / "manager"
    prof.mkdir(parents=True)
    db = prof / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()

    kanban = tmp_path / "hermes-kanban"
    (kanban / ".git" / "objects" / "ab").mkdir(parents=True)
    (kanban / ".git" / "gc.pid").write_text("123")

    facts = rt.collect(
        hermes=hermes,
        fleet_lkg=hermes / "bot" / "fleet_lkg",
        kanban_repo=kanban,
        state_db=db,
    )
    assert facts["fleet_lkg_count"] == 5
    assert facts["state_db_header_ok"] is True
    assert facts["kanban_gc_pid"] is True
    assert facts["kanban_loose_dirs"] >= 1
    # 100% inodes is not synthesizable here; just assert the keys exist.
    assert "inode_used_pct" in facts


def test_bulk_lock_held_warn_then_critical():
    warn = rt.evaluate({"bulk_lock_held_s": 700})
    assert any(f["key"] == "bulk_lock_held" and f["severity"] == "warn" for f in warn)
    crit = rt.evaluate({"bulk_lock_held_s": 3700, "bulk_lock_holder_pid": 99})
    assert any(f["key"] == "bulk_lock_held" and f["severity"] == "critical" for f in crit)


def test_bulk_lock_short_is_quiet():
    assert rt.evaluate({"bulk_lock_held_s": 12}) == []
    assert rt.evaluate({}) == []


def test_parse_lslocks_matches_path(tmp_path):
    lock = tmp_path / "hermes-bulk.lock"
    payload = json.dumps({"locks": [
        {"pid": 42, "start": 1000, "path": str(lock)},
        {"pid": 7, "start": 5, "path": "/run/other.lock"},
    ]})
    pid, held = rt._parse_lslocks(payload, lock, now=1300.0)
    assert pid == 42 and held == 300.0


def test_parse_lslocks_no_match(tmp_path):
    assert rt._parse_lslocks('{"locks": []}', tmp_path / "x.lock", 1.0) == (None, None)


def test_parse_proc_locks_finds_holder():
    text = "1: POSIX  ADVISORY  WRITE 4242 00:18:123456 0 EOF\n"
    assert rt._parse_proc_locks(text, 123456) == 4242
    assert rt._parse_proc_locks(text, 999) is None


def test_pid_start_epoch_parses_stat(tmp_path):
    proc = tmp_path / "proc"
    (proc / "4242").mkdir(parents=True)
    # after ')' the first token is state (field 3); starttime is field 22 ->
    # index 19 after the slice. 100 ticks at SC_CLK_TCK after btime.
    fields = ["S"] + ["0"] * 18 + ["100"]
    (proc / "4242" / "stat").write_text("4242 (some (comm)) " + " ".join(fields))
    (proc / "stat").write_text("btime 1000000\n")
    started = rt._pid_start_epoch(4242, proc)
    assert started is not None
    assert abs(started - (1000000 + 100 / os.sysconf("SC_CLK_TCK"))) < 0.01


def test_bulk_lock_holder_absent_is_none(tmp_path):
    assert rt._bulk_lock_holder(tmp_path / "nope.lock") == (None, None)


def test_bulk_lock_holder_uses_proc_when_lslocks_start_zero(tmp_path, monkeypatch):
    # lslocks reports start=0 for flock(2) locks, so age must come from the
    # holder process start in /proc instead of being dropped.
    lock = tmp_path / "hermes-bulk.lock"
    lock.write_text("")
    ino = lock.stat().st_ino
    proc = tmp_path / "proc"
    (proc / "4242").mkdir(parents=True)
    fields = ["S"] + ["0"] * 18 + ["100"]
    (proc / "4242" / "stat").write_text("4242 (x) " + " ".join(fields))
    (proc / "stat").write_text("btime 1000000\n")
    (proc / "locks").write_text(f"1: FLOCK  ADVISORY  WRITE 4242 00:18:{ino} 0 EOF\n")

    class _P:
        returncode = 0
        stdout = json.dumps({"locks": [{"pid": 4242, "start": 0, "path": str(lock)}]})

    monkeypatch.setattr(rt.subprocess, "run", lambda *a, **k: _P())
    pid, held = rt._bulk_lock_holder(lock, proc)
    assert pid == 4242
    assert held is not None and held > 0


def test_bulk_wrap_violations_flags_long_running():
    entries = [{"unit": "a.service", "type": "oneshot"},
               {"unit": "b.service", "type": "simple"},
               {"unit": "c.service", "type": "oneshot"}]
    v = rt._bulk_wrap_violations(entries)
    assert [e["unit"] for e in v] == ["b.service"]


def test_bulk_wrap_violation_is_critical():
    findings = rt.evaluate({"bulk_wrap_violations": ["tollgate-watchdog.service"]})
    assert any(f["key"] == "bulk_serial_type" and f["severity"] == "critical" for f in findings)


def test_scan_bulk_wrap_dropins_filters_marker_and_conf(tmp_path):
    d = tmp_path / "tollgate-watchdog.service.d"
    d.mkdir(parents=True)
    (d / "20-bulk-serial.conf").write_text(
        "[Service]\nExecStart=/x/bulk-serial.sh /bin/true\n")
    (d / "20-bulk-serial.conf.disabled").write_text("bulk-serial.sh\n")
    other = tmp_path / "other.service.d"
    other.mkdir()
    (other / "x.conf").write_text("no marker here\n")
    entries = rt._scan_bulk_wrap_dropins(tmp_path, type_of=lambda u: "simple")
    assert [e["unit"] for e in entries] == ["tollgate-watchdog.service"]
def test_maybe_gc_kanban_below_threshold_is_noop():
    assert rt.maybe_gc_kanban({"kanban_loose_objects": 10}).startswith("below-threshold")
    assert rt.maybe_gc_kanban({}).startswith("below-threshold")


def test_maybe_gc_kanban_disabled_by_env(monkeypatch):
    monkeypatch.setenv("RESOURCE_TRIPWIRE_GC", "0")
    assert rt.maybe_gc_kanban({"kanban_loose_objects": 9_000_000}) == "disabled"


def test_maybe_gc_kanban_missing_script(monkeypatch, tmp_path):
    monkeypatch.delenv("RESOURCE_TRIPWIRE_GC", raising=False)
    monkeypatch.setattr(rt, "KANBAN_GC_SCRIPT", tmp_path / "nope.sh")
    assert rt.maybe_gc_kanban({"kanban_loose_objects": 9_000_000}).startswith("script-missing")


def test_maybe_gc_kanban_runs_script(monkeypatch, tmp_path):
    monkeypatch.delenv("RESOURCE_TRIPWIRE_GC", raising=False)
    fake = tmp_path / "kanban_gc.sh"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    monkeypatch.setattr(rt, "KANBAN_GC_SCRIPT", fake)
    assert rt.maybe_gc_kanban({"kanban_loose_objects": 9_000_000}) == "ran rc=0"


if __name__ == "__main__":
    codes = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                import tempfile

                if "tmp_path" in fn.__code__.co_varnames:
                    with tempfile.TemporaryDirectory() as d:
                        fn(Path(d))
                else:
                    fn()
                print(f"ok   {name}")
            except Exception as exc:  # noqa: BLE001
                codes = 1
                print(f"FAIL {name}: {exc}")
    sys.exit(codes)
