#!/usr/bin/env python3
"""Tests for disk_offload.py — guarded cold-data offload to the node's store.

The offload tier moves only dirs classified ``offload`` by the disk survey AND
allowed by offload_guard.py (never repos/.hermes/.local/worktrees/toolchains),
rsyncs them to the declared store mount, sha256-verifies, then symlinks back.
Dry-run is the default.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "fleet" / "disk_offload.py"


def _load():
    spec = importlib.util.spec_from_file_location("disk_offload", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def _survey(path, mb, safety):
    return {"candidates": [{"path": path, "mb": mb, "safety": safety,
                            "action": "x"}]}


def test_defaults_are_disabled():
    assert mod.DEFAULTS["enabled"] is False
    assert mod.DEFAULTS["store_mount"] == ""


def test_select_only_offload_class_over_min_size():
    surv = {"candidates": [
        {"path": "/home/u/reports-archive", "mb": 1400, "safety": mod.QUARANTINE,
         "action": "x"},
        {"path": "/home/u/.cache", "mb": 900, "safety": mod.SAFE, "action": "x"},
        {"path": "/home/u/small", "mb": 10, "safety": mod.QUARANTINE,
         "action": "x"},
        {"path": "/home/u/frozen", "mb": 50, "safety": mod.RETAIN, "action": "x"},
    ]}
    out = mod.select(surv, {"min_size_mb": 200})
    assert [c["path"] for c in out] == ["/home/u/reports-archive"]
    assert out[0]["class"] == "offload"


def test_protected_paths_are_refused():
    # offload_guard.py protects project/dev/state trees.
    assert mod.is_protected_path("/home/u/repos/market") is True
    assert mod.is_protected_path("/home/u/.hermes/profiles") is True
    assert mod.is_protected_path("/home/u/toolchains") is True
    assert mod.is_protected_path("/home/u/reports-archive") is False


def test_eligible_respects_idle_gate():
    import time
    now = time.time()
    ok, why = mod.eligible("/x", {"idle_days": 7}, now=now, mtime=now - 8 * 86400)
    assert ok is True
    ok2, why2 = mod.eligible("/x", {"idle_days": 7}, now=now, mtime=now - 3600)
    assert ok2 is False and "idle" in why2


def test_dest_for_builds_store_path():
    assert mod.dest_for("/mnt/cw-store", "cw-offload", "reports") == \
        "/mnt/cw-store/cw-offload/reports"


def test_verify_true_for_identical_tree(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    for d in (a, b):
        (d / "sub").mkdir(parents=True)
        (d / "f.txt").write_text("hello")
        (d / "sub" / "g.bin").write_bytes(b"\x00\x01\x02")
    assert mod.verify(a, b) is True
    (b / "f.txt").write_text("changed")
    assert mod.verify(a, b) is False


def test_verify_honours_custom_exclude(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    (a / "keepdir").mkdir(parents=True)
    (a / "keepdir" / "x").write_text("1")
    (a / "f").write_text("k")
    b.mkdir()
    (b / "f").write_text("k")
    assert mod.verify(a, b) is False  # keepdir not excluded by default
    assert mod.verify(a, b, mod._excl_set({"exclude": ["keepdir/"]})) is True


def test_verify_ignores_excluded_build_dirs(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    (a / "node_modules").mkdir(parents=True)
    (a / "node_modules" / "x").write_text("1")
    (a / "keep").write_text("k")
    b.mkdir()
    (b / "keep").write_text("k")
    assert mod.verify(a, b) is True


def test_main_dry_run_writes_plan_and_deletes_nothing(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    cold = tmp_path / "reports-archive"
    cold.mkdir()
    (cold / "f").write_text("x")
    import os
    old = 100 * 86400
    os.utime(cold, (mod.time.time() - old, mod.time.time() - old))
    surv = {"candidates": [{"path": str(cold), "mb": 500,
                            "safety": mod.QUARANTINE, "action": "x"}]}
    survf = tmp_path / "survey.json"
    survf.write_text(json.dumps(surv))
    polf = tmp_path / "pol.json"
    polf.write_text(json.dumps({"enabled": True, "store_mount": str(store),
                                "store_subdir": "cw-offload", "min_size_mb": 200,
                                "idle_days": 1}))
    out = tmp_path / "plan.json"
    rc = mod.main(["--policy", str(polf), "--survey", str(survf),
                   "--out", str(out), "--dry-run"])
    assert rc == 0
    assert cold.exists()  # nothing removed on dry-run
    plan = json.loads(out.read_text())
    assert plan["moved"] == 0 and len(plan["planned"]) == 1


def test_main_disabled_is_noop(tmp_path, capsys):
    polf = tmp_path / "pol.json"
    polf.write_text(json.dumps({"enabled": False, "store_mount": ""}))
    rc = mod.main(["--policy", str(polf), "--survey", str(tmp_path / "none.json"),
                   "--dry-run"])
    assert rc == 0
    assert "disabled" in capsys.readouterr().out.lower()


def test_store_ready(tmp_path):
    assert mod.store_ready(str(tmp_path), {"require_mount": False}) is True
    assert mod.store_ready("") is False
    assert mod.store_ready(str(tmp_path / "nope")) is False


def test_store_ready_fails_closed_without_mount(tmp_path):
    # A plain dir (not a mountpoint, no sentinel) must NOT be treated as store.
    assert mod.store_ready(str(tmp_path)) is False


def test_survey_fresh_gate(tmp_path):
    s = tmp_path / "survey.json"
    s.write_text("{}")
    now = mod.time.time()
    assert mod.survey_fresh(str(s), 3600, now=now) is True
    assert mod.survey_fresh(str(s), 0, now=now + 10) is False
    assert mod.survey_fresh(str(tmp_path / "missing"), 3600) is False


def test_refresh_survey_missing_script(tmp_path):
    assert mod.refresh_survey({"survey_script": str(tmp_path / "nope.py")},
                              str(tmp_path / "s.json")) is False


def test_survey_config_and_out_are_distinct_paths():
    # The starvation bug: policy and report on the same path.
    assert mod.DEFAULTS["survey_config"] != mod.DEFAULTS["survey_out"]


def test_main_refreshes_the_report_not_the_policy(monkeypatch, tmp_path):
    report = tmp_path / "report.json"
    calls = []

    def fake_refresh(pol, path):
        calls.append(path)
        Path(path).write_text("{}")
        return True

    monkeypatch.setattr(mod, "refresh_survey", fake_refresh)
    polf = tmp_path / "pol.json"
    polf.write_text(json.dumps({"enabled": True, "store_mount": str(tmp_path),
                                "survey_out": str(report), "min_size_mb": 200,
                                "require_mount": False}))
    out = tmp_path / "plan.json"
    mod.main(["--policy", str(polf), "--out", str(out), "--dry-run"])
    assert calls == [str(report)]


def test_ignore_idle_plans_a_recent_dir(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    recent = tmp_path / "recent-archive"
    recent.mkdir()
    (recent / "f").write_text("x")  # touched now -> idle gate blocks
    survf = tmp_path / "survey.json"
    survf.write_text(json.dumps({"candidates": [
        {"path": str(recent), "mb": 500, "safety": mod.QUARANTINE, "action": "x"}]}))
    polf = tmp_path / "pol.json"
    polf.write_text(json.dumps({"enabled": True, "store_mount": str(store),
                                "min_size_mb": 200, "idle_days": 7,
                                "require_mount": False}))
    out = tmp_path / "plan.json"
    mod.main(["--policy", str(polf), "--survey", str(survf), "--out", str(out),
              "--dry-run"])
    assert json.loads(out.read_text())["planned"] == []
    mod.main(["--policy", str(polf), "--survey", str(survf), "--out", str(out),
              "--dry-run", "--ignore-idle"])
    assert len(json.loads(out.read_text())["planned"]) == 1


def test_eligible_missing_path():
    ok, why = mod.eligible("/no/such/path", {"idle_days": 7})
    assert ok is False and why == "missing"


def test_excl_set_from_policy():
    assert "node_modules" in mod._excl_set({"exclude": ["node_modules/"]})


def test_main_apply_moves_and_symlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_ledger", lambda entry: None)
    store = tmp_path / "store"
    store.mkdir()
    cold = tmp_path / "reports-archive"
    cold.mkdir()
    (cold / "f").write_text("data")
    old = mod.time.time() - 100 * 86400
    os.utime(cold, (old, old))
    survf = tmp_path / "survey.json"
    survf.write_text(json.dumps({"candidates": [
        {"path": str(cold), "mb": 500, "safety": mod.QUARANTINE, "action": "x"}]}))
    polf = tmp_path / "pol.json"
    polf.write_text(json.dumps({"enabled": True, "store_mount": str(store),
                                "store_subdir": "cw-offload", "min_size_mb": 200,
                                "idle_days": 1, "require_mount": False}))
    out = tmp_path / "plan.json"
    rc = mod.main(["--policy", str(polf), "--survey", str(survf),
                   "--out", str(out), "--apply"])
    assert rc == 0
    assert cold.is_symlink()
    dst = store / "cw-offload" / "reports-archive"
    assert (dst / "f").read_text() == "data"
    assert Path(os.readlink(cold)) == dst
    assert json.loads(out.read_text())["moved"] == 1


def test_main_refuses_protected_path(tmp_path):
    import os as _os
    protected = tmp_path / "repos"
    (protected / "r").mkdir(parents=True)
    old = mod.time.time() - 100 * 86400
    _os.utime(protected, (old, old))
    survf = tmp_path / "survey.json"
    survf.write_text(json.dumps({"candidates": [
        {"path": str(protected), "mb": 900, "safety": mod.QUARANTINE,
         "action": "x"}]}))
    polf = tmp_path / "pol.json"
    polf.write_text(json.dumps({"enabled": True, "store_mount": str(tmp_path),
                                "min_size_mb": 200, "idle_days": 1}))
    out = tmp_path / "plan.json"
    mod.main(["--policy", str(polf), "--survey", str(survf), "--out", str(out),
              "--dry-run"])
    plan = json.loads(out.read_text())
    assert plan["refused"] and "repos" in plan["refused"][0]["path"]
