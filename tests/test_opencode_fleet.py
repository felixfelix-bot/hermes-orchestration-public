"""Tests for the fleet-aware OpenCode launcher + alias installer."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/fleet/opencode_fleet.py"
ALIAS = ROOT / "scripts/fleet/install_opencode_fleet_alias.sh"

spec = importlib.util.spec_from_file_location("opencode_fleet", SCRIPT)
of = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(of)


def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj))


def _records(now: float):
    return {
        "node-b": {"ts": now - 5000, "record": {"node": "node-b", "headroom_score": 0.93}},
        "node-e": {"ts": now - 5000, "record": {"node": "node-e", "headroom_score": 0.69}},
        "node-f": {"ts": now - 60, "record": {"node": "node-f", "headroom_score": 0.30}},
        "node-a": {"ts": now - 60, "record": {"node": "node-a", "headroom_score": 0.22}},
        "node-c": {"ts": now - 60, "record": {"node": "node-c", "headroom_score": 0.06}},
        "node-d": {"ts": now - 60, "record": {"node": "node-d", "headroom_score": 0.0}},
    }


def test_stale_and_local_nodes_are_never_selected():
    now = time.time()
    best, items = of.pick_node(_records(now), now=now, max_age_s=300, local_node="T14Gen5")
    assert best["node"] == "node-f"
    reasons = {i["node"]: i["reason"] for i in items}
    assert reasons["node-b"] == "stale"
    assert reasons["node-e"] == "stale"
    assert reasons["node-b"] != "ok"


def test_unreachable_node_is_excluded_even_with_highest_headroom():
    now = time.time()
    recs = _records(now)
    # make a fresh node with the highest score but mark it unreachable
    recs["ghost"] = {"ts": now - 10, "record": {"node": "ghost", "headroom_score": 0.99}}
    best, _ = of.pick_node(
        recs, now=now, max_age_s=300, local_node="t14",
        reachable={"ghost": False, "node-f": True, "node-a": True, "node-c": True, "node-d": True},
    )
    assert best["node"] == "node-f"


def test_tie_breakers_prefer_lower_load_more_mem_more_disk():
    now = time.time()
    recs = {
        "a": {"ts": now, "record": {
            "node": "a", "headroom_score": 0.5, "load1_per_cpu": 0.8,
            "mem_available_mb": 1000, "disk_free_gb": 10}},
        "b": {"ts": now, "record": {
            "node": "b", "headroom_score": 0.5, "load1_per_cpu": 0.1,
            "mem_available_mb": 4000, "disk_free_gb": 50}},
    }
    best, _ = of.pick_node(recs, now=now, local_node="t14")
    assert best["node"] == "b"


def test_load_fallback_score_when_headroom_missing():
    now = time.time()
    recs = {"a": {"ts": now, "record": {"node": "a", "load1_per_cpu": 0.2}}}
    best, _ = of.pick_node(recs, now=now, local_node="t14")
    assert best["node"] == "a"
    assert best["score"] == 0.8


def test_no_eligible_returns_none_fail_closed(tmp_path):
    bot = tmp_path / "bot"
    _write(bot / "fleet_health.json", {"node": "T14Gen5", "ts": 1, "headroom_score": 0.9})
    _write(bot / "peers" / "node-f.health.json", {"node": "node-f", "ts": 1, "headroom_score": 0.2})
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "pick", "--bot-dir", str(bot), "--no-probe", "--json"],
        text=True, capture_output=True,
    )
    assert proc.returncode == 2, proc.stderr
    data = json.loads(proc.stdout)
    assert data["pick"] is None


def test_cli_pick_and_list_from_bot_fixture(tmp_path):
    now = time.time()
    bot = tmp_path / "bot"
    _write(bot / "fleet_health.json", {"node": "T14Gen5", "ts": now, "headroom_score": 0.9})
    _write(bot / "peers" / "node-f.health.json", {
        "node": "node-f", "ts": now - 5, "headroom_score": 0.3,
        "load1_per_cpu": 0.1, "mem_available_mb": 4000, "disk_free_gb": 30})
    _write(bot / "peers" / "node-a.health.json", {
        "node": "node-a", "ts": now - 5, "headroom_score": 0.22})
    _write(bot / "peers" / "node-b.health.json", {
        "node": "node-b", "ts": now - 5000, "headroom_score": 0.93})
    pick = subprocess.run(
        [sys.executable, str(SCRIPT), "pick", "--bot-dir", str(bot), "--no-probe"],
        text=True, capture_output=True,
    )
    assert pick.returncode == 0, pick.stderr
    assert pick.stdout.strip() == "node-f"

    lst = subprocess.run(
        [sys.executable, str(SCRIPT), "list", "--bot-dir", str(bot), "--no-probe", "--json"],
        text=True, capture_output=True,
    )
    assert lst.returncode == 0
    nodes = {n["node"]: n for n in json.loads(lst.stdout)["nodes"]}
    assert nodes["node-f"]["eligible"] is True
    assert nodes["node-b"]["reason"] == "stale"


def test_launch_dry_run_builds_durable_tmux_command(tmp_path):
    now = time.time()
    bot = tmp_path / "bot"
    _write(bot / "peers" / "node-f.health.json", {
        "node": "node-f", "ts": now - 5, "headroom_score": 0.3})
    proc = subprocess.run(
        [
            sys.executable, str(SCRIPT), "launch",
            "--bot-dir", str(bot), "--no-probe", "--dry-run", "--json",
            "--repo", "/home/fleet/hermes-orchestration",
        ],
        text=True, capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["node"] == "node-f"
    assert data["session"].startswith("oc-")
    cmd = data["command"]
    assert cmd[:2] == ["ssh", "-t"]
    assert cmd[-2] == "node-f"
    remote = cmd[-1]
    assert "tmux new -A -s" in remote
    assert "screen -dmS" in remote
    assert "repo not found" in remote
    assert "$HOME/repos" in remote


def test_launch_refuses_when_no_eligible(tmp_path):
    now = time.time()
    bot = tmp_path / "bot"
    _write(bot / "peers" / "node-f.health.json", {"node": "node-f", "ts": now - 9999, "headroom_score": 0.3})
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "launch", "--bot-dir", str(bot), "--no-probe", "--dry-run"],
        text=True, capture_output=True,
    )
    assert proc.returncode == 2
    assert "refusing to launch locally" in proc.stderr


def test_alias_installer_is_idempotent_and_can_shadow_opencode(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    env = {**__import__("os").environ, "HOME": str(home)}
    for _ in range(2):
        proc = subprocess.run(
            ["bash", str(ALIAS), "--shadow-opencode"],
            text=True, capture_output=True, env=env,
        )
        assert proc.returncode == 0, proc.stderr
    wrapper = home / ".local/bin/opencode-fleet"
    assert wrapper.is_file() and wrapper.stat().st_mode & 0o111
    assert "opencode_fleet.py" in wrapper.read_text()
    rc = (home / ".bashrc").read_text()
    assert rc.count("# >>> hermes opencode-fleet >>>") == 1
    assert "alias opencode='opencode-fleet'" in rc
    assert "opencode-fleet()" in rc


def test_merge_records_prefers_newer_ts():
    local = {"node-f": {"ts": 10, "record": {"node": "node-f", "headroom_score": 0.1}}}
    remote = {
        "node-f": {"ts": 20, "record": {"node": "node-f", "headroom_score": 0.4}},
        "node-a": {"ts": 15, "record": {"node": "node-a", "headroom_score": 0.2}},
    }
    merged = of.merge_records(local, remote)
    assert merged["node-f"]["record"]["headroom_score"] == 0.4
    assert merged["node-a"]["ts"] == 15


def test_load_remote_records_uses_first_working_host():
    calls = []

    class R:
        def __init__(self, rc, out):
            self.returncode = rc
            self.stdout = out
            self.stderr = ""

    def runner(cmd, **kwargs):
        calls.append(cmd)
        if cmd[-2] == "node-c":
            return R(255, "")
        return R(0, json.dumps({"node-f": {"ts": 99, "record": {"node": "node-f", "headroom_score": 0.5}}}))

    res = of.load_remote_records(("node-c", "node-a"), runner=runner)
    assert "node-f" in res
    assert [c[-2] for c in calls] == ["node-c", "node-a"]
    assert calls[0][-1] == "python3 -"


def test_t14_fixture_with_local_stale_uses_remote_health(monkeypatch, tmp_path):
    now = time.time()
    bot = tmp_path / "bot"
    _write(bot / "fleet_health.json", {"node": "T14Gen5", "ts": now - 99999, "headroom_score": 0.9})
    monkeypatch.setattr(of, "load_remote_records", lambda sources: {
        "node-f": {"ts": now - 10, "record": {"node": "node-f", "headroom_score": 0.3}},
        "node-a": {"ts": now - 10, "record": {"node": "node-a", "headroom_score": 0.22}},
        "T14Gen5": {"ts": now - 99999, "record": {"node": "T14Gen5", "headroom_score": 0.9}},
    })
    records = of.load_records(bot)
    records = of.merge_records(records, of.load_remote_records(("node-c",)))
    best, _ = of.pick_node(records, now=now, local_node="T14Gen5")
    assert best["node"] == "node-f"


def test_host_has_opencode_check_and_launch_refusal(monkeypatch, tmp_path, capsys):
    now = time.time()
    bot = tmp_path / "bot"
    _write(bot / "peers" / "node-c.health.json", {
        "node": "node-c", "ts": now - 5, "headroom_score": 0.5})

    class R:
        returncode = 1
        stdout = ""
        stderr = ""

    assert of.host_has_opencode("node-f", runner=lambda *a, **k: R()) is False
    monkeypatch.setattr(of, "host_has_opencode", lambda node: False)
    rc = of.main(["launch", "--bot-dir", str(bot), "--no-probe", "--dry-run"])
    captured = capsys.readouterr()
    assert rc == 2
    assert "no opencode binary" in captured.err
    # --no-check-binary allows dry-run command generation
    rc2 = of.main(["launch", "--bot-dir", str(bot), "--no-probe", "--dry-run", "--no-check-binary"])
    assert rc2 == 0
