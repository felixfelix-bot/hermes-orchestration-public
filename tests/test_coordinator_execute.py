"""Tests for the remote lease executor."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import coordinator_execute as ce  # noqa: E402


def _item(**over):
    item = {"lease_id": "l1", "board": "b", "task_id": "t1",
            "title": "T", "body": "B", "repo": "", "profile": "worker-base",
            "model": "", "max_runtime_s": 60}
    item.update(over)
    return item


def test_dry_run_smoke_spawns_and_finishes(tmp_path, monkeypatch):
    work = tmp_path / "remote_work"
    monkeypatch.setattr(ce, "WORK", work)
    monkeypatch.setattr(ce, "node_name", lambda: "node-g")
    cfg = dict(ce.DEFAULTS, max_workers=1, dry_run_workers=True)
    (work / "pending").mkdir(parents=True)
    (work / "pending" / "l1.json").write_text(json.dumps(_item()))

    first = ce.run_once(cfg)
    assert first["started"] == ["l1"]

    for _ in range(100):
        if (work / "rc" / "l1").exists():
            break
        time.sleep(0.03)

    second = ce.run_once(cfg)
    assert second["finished"], second
    assert second["finished"][0]["rc"] == 0
    done = json.loads((work / "done" / "l1.json").read_text())
    assert done["lease_id"] == "l1" and done["board"] == "b"
    assert not list((work / "running").glob("*.json"))


def test_cap_respects_max_workers(tmp_path, monkeypatch):
    monkeypatch.setattr(ce, "WORK", tmp_path / "remote_work")
    monkeypatch.setattr(ce, "node_name", lambda: "node-g")
    cfg = dict(ce.DEFAULTS, max_workers=1, dry_run_workers=True)
    work = ce.WORK
    (work / "pending").mkdir(parents=True)
    for lease in ("a", "b", "c"):
        (work / "pending" / f"{lease}.json").write_text(
            json.dumps(_item(lease_id=lease)))
    out = ce.run_once(cfg)
    assert out["cap"] == 1
    assert len(out["started"]) == 1
    assert len(out["pending_left"]) == 2


def test_report_prefers_report_md(tmp_path, monkeypatch):
    work = tmp_path / "remote_work"
    monkeypatch.setattr(ce, "WORK", work)
    (tmp_path / "REPORT.md").write_text("the report")
    log = tmp_path / "log.txt"
    log.write_text("log text")
    cfg = dict(ce.DEFAULTS)
    text = ce._report_text({"repo": "", "workspace_path": str(tmp_path)},
                           tmp_path, log, cfg)
    assert "the report" in text


def test_workdir_isolated_when_no_repo(tmp_path, monkeypatch):
    monkeypatch.setattr(ce, "WORK", tmp_path / "remote_work")
    d = ce._workdir({"lease_id": "l9", "repo": "", "workspace_path": ""})
    assert d.is_dir()
    assert d == tmp_path / "remote_work" / "work" / "l9"


def test_prompt_forbids_board_writes():
    prompt = ce._prompt(_item())
    assert "Do not run any `hermes kanban` write commands" in prompt
    assert "REPORT.md" in prompt


def test_stale_report_md_is_ignored(tmp_path, monkeypatch):
    import os
    monkeypatch.setattr(ce, "WORK", tmp_path / "remote_work")
    repo = tmp_path / "repo"
    repo.mkdir()
    report = repo / "REPORT.md"
    report.write_text("stale report from a previous task")
    os.utime(report, (1, 1))
    log = tmp_path / "log.txt"
    log.write_text("fresh worker log")
    text = ce._report_text({"workspace_path": str(repo)}, repo, log,
                           dict(ce.DEFAULTS), started_ts=time.time())
    assert "fresh worker log" in text
    assert "stale report" not in text
