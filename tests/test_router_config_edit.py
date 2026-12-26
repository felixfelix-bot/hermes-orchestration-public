#!/usr/bin/env python3
"""The frozen-router-config wrapper must be reasoned, audited, and restorable.

Role 29 deploys the tier/benchmark/fallback registries 0444. The drift audit
reports an in-place edit as DRIFTED_LIVE_NEWER and the next converge restores
the repo copy, so the only sanctioned live edit is this wrapper: a required
reason, a backup, the mode lifted only for the editor, the mode restored even
when the editor fails, and an audit row in the ledger.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fleet" / "router_config_edit.sh"


def _env(tmp_path):
    return {
        **os.environ,
        "HERMES_BOT_DIR": str(tmp_path / "bot"),
        "ROUTER_EDIT_LEDGER": str(tmp_path / "ledger.jsonl"),
    }


def _frozen(tmp_path, name="model_tiers.yaml", body="tiers: {}\n"):
    bot = tmp_path / "bot"
    bot.mkdir()
    f = bot / name
    f.write_text(body)
    f.chmod(0o444)
    return f


def _editor(tmp_path, body):
    ed = tmp_path / "ed.sh"
    ed.write_text("#!/bin/sh\n" + body)
    ed.chmod(0o755)
    return str(ed)


def test_refuses_without_reason_and_leaves_the_file_alone(tmp_path):
    f = _frozen(tmp_path)
    r = subprocess.run(["bash", str(SCRIPT), str(f)], capture_output=True, text=True,
                       env=_env(tmp_path))
    assert r.returncode == 2, r.stderr
    assert "--reason is required" in r.stderr
    assert f.read_text() == "tiers: {}\n"
    assert stat.S_IMODE(f.stat().st_mode) == 0o444
    assert not (tmp_path / "ledger.jsonl").exists()


def test_edit_is_backed_up_mode_restored_and_audited(tmp_path):
    f = _frozen(tmp_path)
    ed = _editor(tmp_path, 'printf "tiers: {x: 1}\\n" > "$1"\n')
    r = subprocess.run(
        ["bash", str(SCRIPT), str(f), "--reason", "emergency probe", "--editor", ed],
        capture_output=True, text=True, env=_env(tmp_path),
    )
    assert r.returncode == 0, r.stderr
    assert f.read_text() == "tiers: {x: 1}\n"
    assert stat.S_IMODE(f.stat().st_mode) == 0o444
    backups = list((tmp_path / "bot").glob("model_tiers.yaml.pre-edit-*"))
    assert backups and backups[0].read_text() == "tiers: {}\n"
    rows = [json.loads(line) for line in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["reason"] == "emergency probe"
    assert rows[0]["changed"] is True
    assert rows[0]["sha256_before"] != rows[0]["sha256_after"]


def test_mode_is_restored_even_when_the_editor_fails(tmp_path):
    f = _frozen(tmp_path)
    ed = _editor(tmp_path, 'printf "partial" > "$1"\nexit 7\n')
    r = subprocess.run(
        ["bash", str(SCRIPT), str(f), "--reason", "crash test", "--editor", ed],
        capture_output=True, text=True, env=_env(tmp_path),
    )
    assert r.returncode == 7
    assert stat.S_IMODE(f.stat().st_mode) == 0o444
    assert f.read_text() == "partial"
    assert (tmp_path / "ledger.jsonl").exists()


def test_refuses_paths_outside_the_bot_dir(tmp_path):
    outside = tmp_path / "outside.yaml"
    outside.write_text("x\n")
    bot = tmp_path / "bot"
    bot.mkdir()
    r = subprocess.run(
        ["bash", str(SCRIPT), str(outside), "--reason", "nope",
         "--editor", _editor(tmp_path, "true\n")],
        capture_output=True, text=True, env=_env(tmp_path),
    )
    assert r.returncode == 2
    assert "outside" in r.stderr


def test_role29_deploys_the_registries_read_only():
    """0444 is the advisory half of D-E; the drift cron is the enforced half."""
    tasks = (ROOT / "roles/29-live-router/tasks/main.yml").read_text()
    reg = tasks.split("Install model benchmark + tier registries", 1)[1].split("- name:", 1)[0]
    assert 'mode: "0444"' in reg, "tier/benchmark registries must be read-only"
    fb = tasks.split("Install model fallback map", 1)[1].split("- name:", 1)[0]
    assert 'mode: "0444"' in fb, "model_fallbacks.json must be read-only"
