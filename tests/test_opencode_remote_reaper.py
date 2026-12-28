"""Tests for durable opencode serve/attach helpers and stale-session reaper."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    path = ROOT / "scripts/fleet" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


rem = _load("opencode_remote")
reap = _load("opencode_session_reaper")


def test_serve_command_is_loopback_and_idempotent():
    cmd = rem.build_serve_remote_command(4096)
    assert "opencode" in cmd
    assert "serve --hostname 127.0.0.1 --port" in cmd
    assert "ss -ltn" in cmd and "oc-serve-4096" in cmd
    assert "0.0.0.0" not in cmd


def test_attach_dry_run_builds_serve_tunnel_client():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/fleet/opencode_remote.py"),
         "attach", "--node", "node-f", "--port", "4097", "--local-port", "4098", "--dry-run", "--json"],
        text=True, capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True and data["dry_run"] is True
    assert data["remote_port"] == 4097 and data["local_port"] == 4098
    assert "127.0.0.1:4098:127.0.0.1:4097" in data["tunnel_command"]
    assert data["client_command"][1:] == ["attach", "http://127.0.0.1:4098"]
    assert "127.0.0.1" in " ".join(data["serve_command"])


def test_serve_dry_run_cli():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/fleet/opencode_remote.py"),
         "serve", "--node", "node-a", "--port", "4096", "--dry-run"],
        text=True, capture_output=True,
    )
    assert proc.returncode == 0
    assert "node-a" in proc.stdout
    assert "serve --hostname 127.0.0.1 --port" in proc.stdout


def test_reaper_parsers():
    tmux = reap.parse_tmux(
        "oc-repo 1000 0\noc-serve-4096 2000 1\nother 50 0\n"
    )
    assert [s["name"] for s in tmux] == ["oc-repo", "oc-serve-4096", "other"]
    assert tmux[0]["attached"] is False and tmux[1]["attached"] is True

    screen = reap.parse_screen(
        "There are screens on:\n\t1234.oc-old\t(Detached)\n\t2345.oc-live\t(Attached)\n"
    )
    assert {s["name"]: s["attached"] for s in screen} == {
        "oc-old": False, "oc-live": True,
    }


def test_reaper_evaluate_classifies_stale_attached_and_young():
    now = 100000
    tmux = reap.parse_tmux(
        f"oc-old {now - 90000} 0\noc-young {now - 100} 0\noc-attached {now - 90000} 1\n"
    )
    screen = reap.parse_screen("\t1234.oc-screen-old\t(Detached)\n")
    screen[0]["age_s"] = 90000
    procs = reap.parse_ps("10 90000 opencode serve --port 4096\n11 10 opencode serve --port 4097\n", now=now)
    report = reap.evaluate(tmux, screen, procs, now=now, ttl_s=3600)
    stale_names = {i["name"] for i in report["stale"]}
    assert "oc-old" in stale_names
    assert "oc-screen-old" in stale_names
    assert "opencode-serve" in stale_names  # orphan process reported
    active_names = {i["name"] for i in report["active"]}
    assert "oc-young" in active_names
    assert "oc-attached" in active_names
    assert report["stale_count"] == len(report["stale"])


def test_reaper_apply_never_kills_orphan_processes():
    report = {
        "stale": [
            {"kind": "process", "name": "opencode-serve", "pid": 10,
             "reason": "orphan_process_older_than_ttl"},
        ]
    }
    actions = reap.apply_stale(report)
    assert actions == [{"item": report["stale"][0], "action": "report_only"}]


def test_reaper_cli_json_dry_run(tmp_path):
    out = tmp_path / "reaper.json"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts/fleet/opencode_session_reaper.py"),
         "--ttl-hours", "0.0001", "--json", "--output", str(out)],
        text=True, capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["applied"] is False
    assert "stale" in data and "active" in data
    assert json.loads(out.read_text())["ttl_s"] > 0
