"""Tests for disk_survey.py (role 61-disk-survey)."""
from __future__ import annotations

import importlib.util
import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "fleet" / "disk_survey.py"


def _load():
    spec = importlib.util.spec_from_file_location("disk_survey", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def test_expand_tilde():
    assert mod._expand("~/x") == os.path.expanduser("~/x")


def test_worktree_census_counts_orphans(tmp_path):
    root = tmp_path / "worktrees"
    root.mkdir()
    reg = root / "t_registered"
    reg.mkdir()
    (reg / ".git").write_text("gitdir: /x\n")
    orphan = root / "pr-old"
    orphan.mkdir()
    (orphan / "file").write_bytes(b"x" * 2048)
    old = time.time() - 10 * 86400
    os.utime(orphan, (old, old))
    census = mod.worktree_census({"worktrees_dir": str(root),
                                  "worktree_idle_days": 7,
                                  "du_timeout_s": 30})
    assert census["total"] == 2
    assert census["orphan"] == 1
    assert census["orphan_mb"] == 0  # 2 KB < 1 MB


def test_cache_census_reports_large_dirs(tmp_path):
    big = tmp_path / "bigcache"
    big.mkdir()
    (big / "f").write_bytes(b"0" * (60 * 1_000_000))
    out = mod.cache_census({"cache_dirs": [str(big)], "du_timeout_s": 30})
    assert out and out[0]["path"] == str(big) and out[0]["mb"] >= 50


def test_drop_nested_keeps_outermost():
    assert mod._drop_nested(["/a", "/a/b", "/c"]) == ["/a", "/c"]


def test_cache_census_dedupes_nested(tmp_path):
    parent = tmp_path / "p"
    child = parent / "c"
    child.mkdir(parents=True)
    (parent / "f").write_bytes(b"0" * (60 * 1_000_000))
    (child / "g").write_bytes(b"0" * (60 * 1_000_000))
    out = mod.cache_census({"cache_dirs": [str(parent), str(child)],
                            "du_timeout_s": 30})
    assert [x["path"] for x in out] == [str(parent)]


def test_build_candidates_ranks_and_tags(tmp_path):
    cands = mod.build_candidates(
        {"worktrees_dir": "~/worktrees", "worktree_idle_days": 7,
         "journal_keep_mb": 100, "telemetry_dbs": []},
        caches=[{"path": "/c1", "mb": 500}],
        worktrees={"orphan": 3, "orphan_mb": 7000},
        logs={"stale_gt3d_mb": 300},
        jmb=900,
    )
    assert [c["mb"] for c in cands] == sorted([c["mb"] for c in cands], reverse=True)
    by = {c["id"]: c for c in cands}
    assert by["cache"]["safety"] == mod.SAFE
    assert by["orphan-worktrees"]["safety"] == mod.QUARANTINE
    assert by["journald"]["mb"] == 800
    assert by["stale-logs"]["safety"] == mod.RETAIN


def test_build_plan_orders_by_safety_class_then_size():
    cands = [
        {"id": "review", "path": "/r", "mb": 900, "safety": mod.REVIEW, "action": "x"},
        {"id": "off", "path": "/o", "mb": 500, "safety": mod.QUARANTINE, "action": "x"},
        {"id": "safe2", "path": "/s2", "mb": 100, "safety": mod.SAFE, "action": "x"},
        {"id": "safe1", "path": "/s1", "mb": 800, "safety": mod.SAFE, "action": "x"},
        {"id": "ret", "path": "/t", "mb": 300, "safety": mod.RETAIN, "action": "x"},
    ]
    plan = mod.build_plan(cands)
    assert [p["class"] for p in plan] == [
        "safe-delete", "safe-delete", "retain-prune", "offload", "review"]
    # within a class, largest first
    assert [p["path"] for p in plan[:2]] == ["/s1", "/s2"]
    assert plan[-1]["class"] == "review"


def test_cold_census_reports_large_dirs(tmp_path):
    cold = tmp_path / "sqlite-backups-20261008"
    cold.mkdir()
    (cold / "f").write_bytes(b"0" * (60 * 1_000_000))
    out = mod.cold_census({"cold_dirs": [str(cold)], "min_report_mb": 50,
                           "du_timeout_s": 30})
    assert [c["path"] for c in out] == [str(cold)]


def test_survey_includes_plan(tmp_path):
    cfg = dict(mod.DEFAULTS)
    cfg.update({"roots": [], "cache_dirs": [], "log_dirs": [],
                "telemetry_dbs": [], "worktrees_dir": str(tmp_path / "none")})
    rep = mod.survey(cfg, "h")
    assert "plan" in rep
    assert isinstance(rep["plan"], list)


def test_survey_shape_is_safe_with_empty_config(tmp_path):
    cfg = dict(mod.DEFAULTS)
    cfg.update({"roots": [], "cache_dirs": [], "log_dirs": [],
                "telemetry_dbs": [], "worktrees_dir": str(tmp_path / "none")})
    rep = mod.survey(cfg, "testhost")
    assert rep["host"] == "testhost"
    for key in ("filesystems", "top_dirs", "candidates", "worktrees",
                "reclaimable_mb", "deleted_open"):
        assert key in rep
    assert isinstance(rep["reclaimable_mb"], int)
    assert "disk survey testhost" in mod.render(rep)


def test_main_writes_json(tmp_path):
    cfgfile = tmp_path / "cfg.json"
    cfgfile.write_text(json.dumps({"roots": [], "cache_dirs": [],
                                   "log_dirs": [], "telemetry_dbs": [],
                                   "worktrees_dir": str(tmp_path / "none")}))
    out = tmp_path / "out.json"
    rc = mod.main(["--config", str(cfgfile), "--out", str(out),
                   "--host", "h1", "--json"])
    assert rc == 0
    rep = json.loads(out.read_text())
    assert rep["host"] == "h1"


def test_filesystems_smoke():
    assert isinstance(mod.filesystems(), list)


def test_top_dirs_smoke(tmp_path):
    big = tmp_path / "big"
    big.mkdir()
    (big / "f").write_bytes(b"0" * 2_000_000)
    out = mod.top_dirs({"roots": [str(tmp_path)], "depth": 1,
                        "min_report_mb": 1, "top_n": 5, "du_timeout_s": 30})
    assert any("big" in d["path"] for d in out)


def test_journal_docker_deleted_smoke():
    assert mod.journal_mb() >= 0
    assert isinstance(mod.docker_census(), dict)
    assert isinstance(mod.deleted_open(), list)
