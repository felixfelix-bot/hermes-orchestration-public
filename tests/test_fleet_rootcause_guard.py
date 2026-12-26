#!/usr/bin/env python3
"""Unit tests for fleet_rootcause_guard (§14.9/14.10). Run:
  python3 -m pytest tests/test_fleet_rootcause_guard.py -q
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load(name):
    spec = importlib.util.spec_from_file_location(
        name, HERE.parent / "scripts" / "fleet" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


g = _load("fleet_rootcause_guard")


def _t(board, tid, title, status="blocked", body=""):
    return {"board": board, "id": tid, "title": title, "body": body,
            "status": status}


def test_classify_groups_disk_treadmill():
    tasks = [
        _t("admin", "t_root", "Disk regrowth root-cause: guarded worktree reaper"),
        _t("admin", "t_c1", "Disk cleanup: 93% used (17G free)"),
        _t("admin", "t_c2", "Disk cleanup: 84% used (36G free)"),
        _t("admin", "t_other", "Fix flaky test"),
    ]
    groups = g.classify(tasks)
    assert len(groups) == 1
    assert groups[0]["family"] == "disk"
    assert groups[0]["rootcause"]["id"] == "t_root"
    assert {d["id"] for d in groups[0]["duplicates"]} == {"t_c1", "t_c2"}


def test_classify_ignores_rootcause_in_done():
    tasks = [_t("admin", "t_root", "root-cause reaper", status="done"),
             _t("admin", "t_c1", "Disk cleanup: 90%")]
    assert g.classify(tasks) == []


def test_did_is_deterministic():
    assert g.did_for("t_a", "disk") == g.did_for("t_a", "disk")
    assert g.did_for("t_a", "disk") != g.did_for("t_b", "disk")


def test_keep_newest_duplicate_logic():
    # mirrors run(): sorted by created_at, keep the newest
    dups = [dict(_t("admin", "t_f4e870d0", "Disk cleanup A"), created_at=100),
            dict(_t("admin", "t_b9efe2c0", "Disk cleanup B"), created_at=200),
            dict(_t("admin", "t_e22ed547", "Disk cleanup C"), created_at=300)]
    ordered = sorted(dups, key=lambda d: (d["created_at"], d["id"]))
    keep = ordered[-1]["id"]
    assert keep == "t_e22ed547"
    archive = [d["id"] for d in ordered if d["id"] != keep]
    assert set(archive) == {"t_f4e870d0", "t_b9efe2c0"}


if __name__ == "__main__":
    import sys
    failed = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print("FAIL", name, exc)
    sys.exit(1 if failed else 0)
