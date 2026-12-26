#!/usr/bin/env python3
"""Tests for the disk_guard.py action ladder (WARN/CRITICAL reclaim tiers)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "scripts" / "fleet" / "disk_guard.py"


def _load():
    spec = importlib.util.spec_from_file_location("disk_guard", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


def test_defaults_expose_ladder_keys():
    for k in ("journal_keep_mb", "apt_clean", "offload_on_critical"):
        assert k in mod.DEFAULTS


def test_safe_reclaim_journal_vacuum(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "_run", lambda cmd, timeout=1800: calls.append(cmd) or "")
    out = mod.safe_reclaim({"journal_keep_mb": 100, "apt_clean": False})
    assert any("--vacuum-size=100M" in c for c in calls)
    assert out and "journal" in out[0]


def test_safe_reclaim_skips_when_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "_run", lambda cmd, timeout=1800: calls.append(cmd) or "")
    out = mod.safe_reclaim({"journal_keep_mb": 0, "apt_clean": False})
    assert calls == []
    assert out == []


def _run_main(monkeypatch, tmp_path, free, cfg):
    import json
    calls = []
    monkeypatch.setattr(mod, "free_gb", lambda path: free)
    monkeypatch.setattr(mod, "_run", lambda cmd, timeout=1800: calls.append(("run", cmd)) or "")
    monkeypatch.setattr(mod, "_spawn", lambda cmd, timeout=1800: calls.append(("spawn", cmd)))
    cfgf = tmp_path / "g.json"
    cfgf.write_text(json.dumps(cfg))
    mod.main(["--config", str(cfgf)])
    return calls


def test_critical_runs_reaper_and_offload(monkeypatch, tmp_path):
    cfg = {"path": "/", "warn_gb": 20, "critical_gb": 12,
           "reclaim_on_critical": True, "prune_docker": False,
           "journal_keep_mb": 100, "apt_clean": False, "offload_on_critical": True}
    calls = _run_main(monkeypatch, tmp_path, free=5.0, cfg=cfg)
    spawns = [c for kind, c in calls if kind == "spawn"]
    assert any("guarded_reaper.py" in " ".join(c) for c in spawns)
    assert any("disk_offload.py" in " ".join(c) for c in spawns)
    assert any("--vacuum-size=100M" in c for kind, c in calls if kind == "run" and isinstance(c, list))


def test_warn_does_not_run_reaper(monkeypatch, tmp_path):
    cfg = {"path": "/", "warn_gb": 20, "critical_gb": 12,
           "reclaim_on_critical": True, "prune_docker": False,
           "journal_keep_mb": 100, "apt_clean": False, "offload_on_critical": True}
    calls = _run_main(monkeypatch, tmp_path, free=15.0, cfg=cfg)
    assert not [c for kind, c in calls if kind == "spawn"]
    assert any("--vacuum-size=100M" in c for kind, c in calls if kind == "run")


def test_healthy_disk_does_nothing(monkeypatch, tmp_path):
    cfg = {"path": "/", "warn_gb": 20, "critical_gb": 12,
           "reclaim_on_critical": True, "prune_docker": False,
           "journal_keep_mb": 100, "apt_clean": False, "offload_on_critical": True}
    calls = _run_main(monkeypatch, tmp_path, free=200.0, cfg=cfg)
    assert calls == []


def test_safe_reclaim_apt_clean(monkeypatch):
    calls = []
    monkeypatch.setattr(mod, "_run", lambda cmd, timeout=1800: calls.append(cmd) or "")
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/" + name)
    out = mod.safe_reclaim({"journal_keep_mb": 0, "apt_clean": True})
    assert any("apt-get" in c for c in calls)
    assert out and "apt" in out[0]


def test_docker_prune_missing_docker(monkeypatch):
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)
    assert mod.docker_prune({"prune_docker": True}, aggressive=False) == \
        ["docker: not installed"]


def test_docker_prune_aggressive_with_dind(monkeypatch):
    calls = []
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(mod, "_run",
                        lambda cmd, timeout=1800: calls.append(cmd) or "true")
    out = mod.docker_prune({"prune_docker": True,
                            "prune_dind_container": "dind"},
                           aggressive=True)
    assert any("image" in c for c in calls)
    assert any("dind" in c for c in calls)
    assert len(out) >= 4


def test_guarded_reaper_and_offload_spawn(monkeypatch):
    seen = []
    monkeypatch.setattr(mod, "_spawn", lambda cmd, timeout=1800: seen.append(cmd))
    mod.guarded_reaper({})
    mod.disk_offload({"offload_store_mount": "/mnt/x"})
    joined = [" ".join(c) for c in seen]
    assert any("guarded_reaper.py" in j for j in joined)
    assert any("disk_offload.py" in j and "--store" in j for j in joined)


def test_run_and_last_real():
    assert mod._last(["/bin/sh", "-c", "printf hi"]) == "hi"
