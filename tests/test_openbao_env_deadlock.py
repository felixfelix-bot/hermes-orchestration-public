#!/usr/bin/env python3
"""Regression tests for the 2026-10-08 zai-proxy / OpenBao router outage.

Symptom: hermes repeatedly printed
    🔄 Primary model failed — switching to fallback: ... via zai
because zai-proxy.service (127.0.0.1:9099, hermes' model.base_url) was wedged.

Root cause: openbao-env.service ran a SYNCHRONOUS
`systemctl --user try-restart zai-proxy.service` from its ExecStartPost, while
zai-proxy.service is ordered After=/Wants=openbao-env.service. The restart job
waited for openbao-env to finish, openbao-env waited for the restart to return,
and Type=oneshot defaults TimeoutStartSec to infinity — so it never timed out.
The live ExecStartPost and openbao-env.timer existed only as hand edits.

The fix has two parts:
  (a) the materializer only materializes (no restart) and carries a finite
      TimeoutStartSec, and the refresh timer is tracked + deployed by role 29;
  (b) the reload is DECOUPLED into openbao-providers-reload.path
      (PathChanged=providers.env) -> openbao-providers-reload.service
      (try-restart zai-proxy), and openbao_env_file.py is idempotent so the path
      unit fires only on a real key change, not on every 5-minute timer tick.
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts" / "fleet"))

import managed_manifest as mm  # noqa: E402

UNIT = ROOT / "systemd" / "openbao-env.service"
TIMER = ROOT / "systemd" / "openbao-env.timer"
RELOAD_PATH = ROOT / "systemd" / "openbao-providers-reload.path"
RELOAD_SVC = ROOT / "systemd" / "openbao-providers-reload.service"
DROPIN = ROOT / "systemd" / "zai-proxy.service.d" / "openbao-keys.conf"
MATERIALIZER = ROOT / "scripts" / "fleet" / "openbao_env_file.py"
DEFAULTS = ROOT / "roles" / "29-live-router" / "defaults" / "main.yml"
TASKS = ROOT / "roles" / "29-live-router" / "tasks" / "main.yml"
MANIFEST = ROOT / "state" / "fleet" / "managed_files.json"

_EXEC_PREFIXES = ("ExecStart=", "ExecStartPost=", "ExecStartPre=", "ExecStop=")


def _exec_lines(path: Path) -> list[str]:
    out = []
    for raw in path.read_text().splitlines():
        s = raw.strip()
        if any(s.startswith(p) for p in _EXEC_PREFIXES):
            out.append(s)
    return out


# ── (a) materializer must not restart, must be bounded, timer tracked ───────


def test_materializer_never_restarts_the_proxy():
    """A restart issued from openbao-env's own transaction deadlocks against
    zai-proxy's After=openbao-env ordering (the 2026-10-08 outage). The restart
    must live in the decoupled path/service units instead."""
    offenders = [l for l in _exec_lines(UNIT) if re.search(r"restart\s+zai-proxy", l)]
    assert not offenders, (
        "openbao-env.service restarts zai-proxy from its own transaction — this "
        "is the deadlock; reload belongs in openbao-providers-reload.service: "
        f"{offenders}")


def test_materializer_has_finite_start_timeout():
    m = re.search(r"^\s*TimeoutStartSec=(\S+)\s*$", UNIT.read_text(), re.M)
    assert m, "openbao-env.service lost its TimeoutStartSec guard"
    assert m.group(1).lower() not in {"infinity", "0"}, (
        f"TimeoutStartSec={m.group(1)} does not bound a hung ExecStart")


def test_refresh_timer_is_tracked_and_armed():
    assert TIMER.is_file(), "the OpenBao refresh timer is untracked again"
    text = TIMER.read_text()
    assert "OnUnitActiveSec=" in text, "timer no longer re-runs on a schedule"
    assert "WantedBy=timers.target" in text, "timer is not enabled at login"
    assert not re.search(r"^\s*Unit=", text, re.M), (
        "timer overrides Unit=; it must trigger the materializer by name")


# ── (b) decoupled reload path/service ───────────────────────────────────────


def test_reload_path_watches_the_provider_env_file():
    assert RELOAD_PATH.is_file(), "openbao-providers-reload.path is missing"
    text = RELOAD_PATH.read_text()
    assert re.search(r"^\s*PathChanged=.*hermes-openbao/providers\.env\s*$", text, re.M), (
        "path unit does not watch %t/hermes-openbao/providers.env")
    assert re.search(r"^\s*Unit=openbao-providers-reload\.service\s*$", text, re.M), (
        "path unit does not activate openbao-providers-reload.service")
    assert "WantedBy=paths.target" in text, "path unit is not enabled at login"


def test_reload_service_try_restarts_the_proxy():
    assert RELOAD_SVC.is_file(), "openbao-providers-reload.service is missing"
    execs = _exec_lines(RELOAD_SVC)
    assert any("try-restart zai-proxy" in l for l in execs), (
        "reload service does not try-restart zai-proxy")
    # try-restart (not restart): a down proxy is the watchdog's job to start.
    assert all(" restart zai-proxy" not in l or "try-restart zai-proxy" in l
               for l in execs), "reload service must use try-restart, not restart"
    assert re.search(r"^\s*After=openbao-env\.service\s*$", RELOAD_SVC.read_text(), re.M), (
        "reload service must be ordered after the materializer")


# ── role wiring + drop-in syntax ────────────────────────────────────────────


def test_role_deploys_and_enables_all_units():
    defaults = DEFAULTS.read_text()
    tasks = TASKS.read_text()
    for unit in ("openbao-env.service", "openbao-env.timer",
                 "openbao-providers-reload.service", "openbao-providers-reload.path"):
        assert unit in defaults, f"role 29 does not track {unit}"
    assert "router_openbao_env_units" in tasks, "role 29 no longer installs the units"
    assert "router_openbao_env_enable" in tasks, "role 29 no longer enables the units"
    assert "enable --now" in tasks, "role 29 does not enable the timer/path"
    # The cold-review finding: enabling the units must not fail silently.
    enable_block = tasks.split("router_openbao_env_enable", 1)[1]
    assert "failed_when: false" not in enable_block.split("D-141", 1)[0], (
        "the enable step swallows failures; a silent failure leaves the "
        "deadlock-capable unit live")


def test_openbao_dropin_has_no_directive_before_first_section():
    """systemd logs 'Assignment outside of section. Ignoring.' for any
    non-comment line before the first [Section]; the old `// SPDX` line did."""
    for i, raw in enumerate(DROPIN.read_text().splitlines(), 1):
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        if s.startswith("[") and s.endswith("]"):
            return
        raise AssertionError(
            f"{DROPIN.name}:{i}: '{s}' precedes the first [Section] (old '// SPDX')")
    raise AssertionError("no [Section] header found in the openbao drop-in")


def test_openbao_units_are_manifest_managed():
    """No D-141 unmanaged-file hole: every unit (incl. the new .path) must be
    covered by the repo-authority manifest so drift is enforced."""
    man = json.loads(MANIFEST.read_text())
    covered = {m.repo_path for m in mm.expand(man, mm.repo_root())}
    for rel in ("systemd/openbao-env.service", "systemd/openbao-env.timer",
                "systemd/openbao-providers-reload.service",
                "systemd/openbao-providers-reload.path"):
        assert rel in covered, f"{rel} is not covered by managed_files.json"


# ── materializer idempotence (what makes the path unit change-only) ─────────


def test_materializer_skips_write_when_content_unchanged(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("oef", MATERIALIZER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["oef"] = mod
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.fs, "get_secret",
                        lambda name, node=False: {"B": "2", "A": "1"})

    out = tmp_path / "providers.env"
    assert mod.main(["--name", "providers", "--out", str(out)]) == 0
    capsys.readouterr()
    ino = out.stat().st_ino

    # A second identical run must NOT rewrite (an os.replace would change the
    # inode and fire openbao-providers-reload.path every 5-minute timer tick).
    assert mod.main(["--name", "providers", "--out", str(out)]) == 0
    assert out.stat().st_ino == ino, "identical second run rewrote the file"
    assert "unchanged" in capsys.readouterr().out
