"""fleet-scheduler-liveness must be SILENT when healthy.

Regression (2026-10-09, job 5a6db18662a5): the script printed a status line on
EVERY run, including healthy ones. Its cron is a no_agent job whose stdout is
delivered VERBATIM to the operator group, so once the script was actually
runnable it would have sent

    [fleet-scheduler-liveness] ok: active, NRestarts=0

every 10 minutes — 144 messages/day of noise. (Before the fix it never ran at
all: 'Script not found' every tick.) The house contract for no_agent monitors
delivering to the operator: EMPTY stdout when healthy, output only when there is
something to report. A manual `--json` invocation still prints, for operators.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "fleet" / "fleet_scheduler_liveness.py"


def _load():
    spec = importlib.util.spec_from_file_location("fsl", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fsl"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def mod(tmp_path, monkeypatch):
    m = _load()
    monkeypatch.setattr(m, "STATE", tmp_path / "fsl.json")
    return m


def test_healthy_run_is_silent(mod, monkeypatch, capsys):
    monkeypatch.setattr(mod, "_systemctl", lambda *a: "active" if a[0] == "is-active" else "0")
    rc = mod.main([])
    out = capsys.readouterr()
    assert rc == 0
    assert out.out == "", f"healthy run must print nothing, got: {out.out!r}"


def test_healthy_run_still_records_state(mod, monkeypatch):
    monkeypatch.setattr(mod, "_systemctl", lambda *a: "active" if a[0] == "is-active" else "7")
    mod.main([])
    assert mod.STATE.exists(), "state file must still be written when healthy"
    assert '"restarts": 7' in mod.STATE.read_text()


def test_critical_run_prints_and_exits_2(mod, monkeypatch, capsys):
    monkeypatch.setattr(mod, "_systemctl", lambda *a: "inactive" if a[0] == "is-active" else "0")
    rc = mod.main([])
    out = capsys.readouterr()
    assert rc == 2
    assert "critical" in out.out, "a critical run must say so on stdout"


def test_crash_loop_is_critical(mod, monkeypatch, capsys):
    mod.STATE.write_text('{"restarts": 5}')
    monkeypatch.setattr(mod, "_systemctl", lambda *a: "active" if a[0] == "is-active" else "9")
    rc = mod.main([])
    out = capsys.readouterr()
    assert rc == 2
    assert "crash-looping" in out.out


def test_json_flag_always_prints_even_when_healthy(mod, monkeypatch, capsys):
    monkeypatch.setattr(mod, "_systemctl", lambda *a: "active" if a[0] == "is-active" else "0")
    rc = mod.main(["--json"])
    out = capsys.readouterr()
    assert rc == 0
    assert '"status": "ok"' in out.out, "--json is for operators; it must print"
