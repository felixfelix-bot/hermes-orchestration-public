#!/usr/bin/env python3
"""Tests for profile_offload.py (Phase B) + the offload_guard exception."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = ROOT / "scripts" / "fleet"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, FLEET / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load("offload_guard")
po = _load("profile_offload")


def test_guard_blocks_profile_by_default_but_allows_when_named():
    p = "/home/u/.hermes/profiles/worker-x"
    assert guard.is_protected(p) is True
    assert guard.is_protected(p, allow_profile="worker-x") is False
    # the exception is exact-name and profile-only
    assert guard.is_protected(p, allow_profile="other") is True
    assert guard.is_protected("/home/u/.hermes", allow_profile="x") is True
    assert guard.is_protected("/home/u/.hermes/profiles", allow_profile="profiles") is True


def test_profile_safe_rules():
    now = 1_000_000_000.0
    old = now - 40 * 86400
    # allowed: idle, not protected, no cwd
    ok, why = po.profile_safe("worker-x", old, now, 30, set(), ["manager"])
    assert ok is True
    # blocked: manager
    assert po.profile_safe("manager", old, now, 30, set(), ["manager"])[0] is False
    # blocked: live cwd
    assert po.profile_safe("worker-x", old, now, 30, {"worker-x"}, [])[0] is False
    # blocked: recent
    assert po.profile_safe("worker-x", now - 3600, now, 30, set(), [])[0] is False


def test_activity_mtime_prefers_state_db(tmp_path):
    prof = tmp_path / "p"
    prof.mkdir()
    import os
    old = po.time.time() - 40 * 86400
    (prof / "state.db").write_bytes(b"x")
    os.utime(prof / "state.db", (old, old))
    os.utime(prof, (po.time.time(), po.time.time()))  # dir churned fresh
    assert po.activity_mtime(prof) == os.stat(prof / "state.db").st_mtime
    assert po.activity_mtime(prof) < po.time.time() - 30 * 86400


def test_offload_one_refuses_non_profile_path(tmp_path):
    item = {"name": "repos", "path": "/home/u/repos", "mb": 900}
    pol = {"store_mount": str(tmp_path), "store_subdir": "cw-offload/profiles",
           "require_mount": False}
    assert po.offload_one(item, pol, applied=False) == "guard-refused"


def test_main_dry_run_lists_idle_profile(tmp_path, capsys):
    root = tmp_path / "profiles"
    prof = root / "worker-idle"
    (prof / "state").mkdir(parents=True)
    (prof / "state" / "state.db").write_bytes(b"x" * 2000)
    import os
    old = po.time.time() - 45 * 86400
    os.utime(prof, (old, old))
    os.utime(prof / "state" / "state.db", (old, old))
    store = tmp_path / "store"
    store.mkdir()
    polf = tmp_path / "pol.json"
    polf.write_text(json.dumps({"enabled": True, "store_mount": str(store),
                                "store_subdir": "cw-offload/profiles",
                                "require_mount": False, "idle_days": 30,
                                "min_size_mb": 0, "protected": ["manager"]}))
    out = tmp_path / "plan.json"
    rc = po.main(["--policy", str(polf), "--profiles-root", str(root),
                  "--out", str(out), "--dry-run"])
    assert rc == 0
    plan = json.loads(out.read_text())
    assert plan["candidates"] == 1
    assert "WOULD MOVE" in capsys.readouterr().out
    assert prof.exists()  # dry-run keeps it
