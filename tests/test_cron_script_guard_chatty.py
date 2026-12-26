"""Chatty no_agent cron guard tests."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts" / "fleet"))
import cron_script_guard as guard  # noqa: E402


def _job(tmp_path, payloads):
    jobs = tmp_path / "jobs.json"
    output = tmp_path / "output"
    job = {"id": "j1", "name": "fleet-handshake-release", "enabled": True,
           "no_agent": True, "deliver": "signal",
           "schedule": {"display": "20 7 * * *"}, "script": "ok.py"}
    jobs.write_text(json.dumps([job]))
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "ok.py").write_text("")
    for i, payload in enumerate(payloads):
        d = output / "j1"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{i}.md").write_text("# cron run\n---\n" + payload)
    return jobs, scripts, output


def test_identical_three_runs_are_a_finding(tmp_path):
    jobs, scripts, output = _job(tmp_path, ["same\n"] * 3)
    items = guard.findings(guard.load_jobs(jobs), scripts, output)
    assert any(item["kind"] == "chatty no-op cron" for item in items)
    rendered = guard.render(items)
    assert "fleet-handshake-release" in rendered
    assert "20 7 * * *" in rendered


def test_different_payloads_are_healthy(tmp_path):
    jobs, scripts, output = _job(tmp_path, ["a\n", "b\n", "c\n"])
    assert not guard.findings(guard.load_jobs(jobs), scripts, output)


def test_only_two_runs_are_healthy(tmp_path):
    jobs, scripts, output = _job(tmp_path, ["same\n"] * 2)
    assert not guard.findings(guard.load_jobs(jobs), scripts, output)


def test_silent_run_breaks_identical_streak(tmp_path):
    jobs, scripts, output = _job(tmp_path, ["same\n", "**Status:** silent (empty output)\n", "same\n", "same\n"])
    assert not guard.findings(guard.load_jobs(jobs), scripts, output)


def test_healthy_output_is_empty(tmp_path):
    jobs, scripts, output = _job(tmp_path, ["a\n", "b\n", "c\n"])
    assert guard.render(guard.findings(guard.load_jobs(jobs), scripts, output)) == ""
