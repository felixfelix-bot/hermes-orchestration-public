#!/usr/bin/env python3
"""Tests for the cooldown-guarded router reload (router_reload.sh).

2026-10-09 router flap: role 29's router-reload handler restarts zai-proxy on
every converge, and a converge retry loop flapped :9099. The guard must let one
restart through, then skip subsequent ones inside the cooldown window, leave a
down proxy to proxy-watchdog, and never fail.
"""
from __future__ import annotations

import os
import subprocess
import stat
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fleet" / "router_reload.sh"


def _fake_systemctl(tmp_path: Path, active: bool) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    calls = tmp_path / "systemctl.calls"
    sc = bindir / "systemctl"
    sc.write_text(
        "#!/bin/bash\n"
        f'echo "$@" >> {calls}\n'
        "# args: --user is-active|restart <unit>\n"
        'for a in "$@"; do case "$a" in is-active) exit '
        + ("0" if active else "1")
        + " ;; esac; done\n"
        "exit 0\n"
    )
    sc.chmod(sc.stat().st_mode | stat.S_IEXEC)
    return calls


def _run(tmp_path: Path, active: bool, env_extra: dict):
    calls = _fake_systemctl(tmp_path, active)
    if calls.exists():
        calls.unlink()
    env = {
        "HOME": str(tmp_path),
        "HERMES_HOME": str(tmp_path / ".hermes"),
        "PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin",
        **env_extra,
    }
    r = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True,
                       env=env, timeout=30)
    return r, calls.read_text() if calls.exists() else ""


def test_first_reload_restarts(tmp_path):
    r, calls = _run(tmp_path, True, {"ROUTER_RELOAD_COOLDOWN_S": "180"})
    assert r.returncode == 0
    assert "restart zai-proxy.service" in calls
    assert (tmp_path / ".hermes" / "bot" / ".router_reload_last").exists()


def test_second_reload_within_cooldown_skips(tmp_path):
    env = {"ROUTER_RELOAD_COOLDOWN_S": "180"}
    _run(tmp_path, True, env)
    r2, calls2 = _run(tmp_path, True, env)
    assert r2.returncode == 0
    assert "restart zai-proxy.service" not in calls2
    assert "cooldown" in r2.stdout


def test_reload_after_cooldown_restarts(tmp_path):
    # COOLDOWN=0 => the window is always expired, so a restart is allowed.
    _run(tmp_path, True, {"ROUTER_RELOAD_COOLDOWN_S": "0"})
    r2, calls2 = _run(tmp_path, True, {"ROUTER_RELOAD_COOLDOWN_S": "0"})
    assert r2.returncode == 0
    assert "restart zai-proxy.service" in calls2


def test_down_proxy_is_left_to_watchdog(tmp_path):
    r, calls = _run(tmp_path, False, {"ROUTER_RELOAD_COOLDOWN_S": "180"})
    assert r.returncode == 0
    assert "restart zai-proxy.service" not in calls
    assert "proxy-watchdog" in r.stdout
