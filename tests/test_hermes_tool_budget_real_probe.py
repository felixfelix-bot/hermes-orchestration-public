"""Hermetic tests for the bounded real-model tool-budget probe.

No provider is contacted: event and plugin-log parsing run against recorded shapes.
"""
from __future__ import annotations

import json
import stat

import pytest

from scripts.eval.hermes_tool_budget_real_probe import (
    _run_arm,
    assess_omitted_probe,
    build_probe_config,
    clean_env,
    compare_probe_runs,
    parse_catalog_log,
    parse_events,
    run_probe,
)


EVENTS = "\n".join([
    '{"type":"step_start","timestamp":1000,"part":{"type":"step-start"}}',
    '{"type":"tool_use","timestamp":1100,"part":{"tool":"read",'
    '"state":{"status":"completed","input":{"path":"probe.txt"}}}}',
    '{"type":"step_finish","timestamp":1200,"part":{"type":"step-finish","cost":0.1,'
    '"tokens":{"input":100,"output":4,"reasoning":2,"cache":{"read":30,"write":5}}}}',
    '{"type":"step_start","timestamp":1300,"part":{"type":"step-start"}}',
    '{"type":"tool_use","timestamp":1400,"part":{"tool":"shell",'
    '"state":{"status":"error","input":{"command":"false"}}}}',
    '{"type":"step_finish","timestamp":1500,"part":{"type":"step-finish","cost":0.2,'
    '"tokens":{"input":50,"output":1,"reasoning":0,"cache":{"read":10,"write":0}}}}',
    '{"type":"text","timestamp":1600,"part":{"type":"text","text":"DONE"}}',
    'not json',
])


def test_lowercase_nested_agent_configuration_is_removed():
    env = clean_env({
        "opencode_session_id": "nested",
        "OpEnCoDe": "/bin/opencode",
        "ai_agent": "nested",
        "PATH": "/bin",
    })
    assert env == {"PATH": "/bin"}


def test_probe_config_uses_only_absolute_trial_telemetry(tmp_path):
    telemetry = tmp_path / "telemetry.jsonl"
    config = build_probe_config(tmp_path / "plugin", "observe", telemetry)
    options = config["plugins"][0]["options"]
    assert options["mode"] == "observe"
    assert options["telemetryFile"] == str(telemetry.resolve())
    with pytest.raises(ValueError, match="absolute"):
        build_probe_config(tmp_path / "plugin", "observe", "relative.jsonl")


def test_clean_env_drops_nested_opencode_location_and_config():
    env = clean_env({
        "PATH": "/bin",
        "HOME": "/live/home",
        "OPENCODE": "/bin/opencode",
        "OPENCODE_SESSION_ID": "ses_nested",
        "OPENCODE_CONFIG_CONTENT": '{"plugins":["other"]}',
        "AI_AGENT": "nested",
        "DEEPSEEK_API_KEY": "provider-key-still-needed",
    })
    assert env["PATH"] == "/bin"
    assert env["HOME"] == "/live/home"
    assert env["DEEPSEEK_API_KEY"] == "provider-key-still-needed"
    assert not any(key.startswith("OPENCODE") for key in env)
    assert "AI_AGENT" not in env


def test_parse_events_aggregates_tokens_cache_cost_steps_and_tool_status():
    result = parse_events(EVENTS)
    assert result["steps"] == 2
    assert result["cost"] == 0.30000000000000004
    assert result["tokens"] == {
        "input": 150, "output": 5, "reasoning": 2,
        "cacheRead": 40, "cacheWrite": 5,
    }
    assert result["toolCalls"] == {"read": 1, "shell": 1}
    assert result["toolSucceeded"] == 1
    assert result["toolFailed"] == 1
    assert result["text"] == "DONE"


def test_parse_catalog_log_reads_prefixed_logs_and_raw_telemetry():
    log = "\n".join([
        'timestamp=x [hermes-tool-budget] {"kind":"catalog","mode":"observe",'
        '"count":12,"serializedBytes":100}',
        'timestamp=x [hermes-tool-budget] {"kind":"request","mode":"observe",'
        '"ids":["read"],"count":12,"serializedBytes":100}',
        '{"kind":"request","mode":"observe","ids":["read"],'
        '"count":12,"serializedBytes":100}',
        '{"kind":"catalog","mode":"observe","count":20,"serializedBytes":120}',
        'unrelated stderr',
    ])
    assert parse_catalog_log(log) == [
        {"mode": "observe", "ids": ["read"], "count": 12, "serializedBytes": 100},
        {"mode": "observe", "ids": ["read"], "count": 12, "serializedBytes": 100},
    ]


def test_omitted_probe_requires_tool_absent_and_not_called():
    result = assess_omitted_probe(
        {"text": " MISSING_SUBAGENT\n", "toolCalls": {}, "toolFailed": 0},
        {"ids": ["edit", "execute", "read"]},
        "subagent",
    )
    assert result["ok"] is True
    assert result["checks"]["toolNotAdvertised"] is True
    assert result["checks"]["expectedReply"] is True

    leaked = assess_omitted_probe(
        {"text": "MISSING_SUBAGENT", "toolCalls": {}, "toolFailed": 0},
        {"ids": ["read", "subagent"]},
        "subagent",
    )
    assert leaked["ok"] is False
    assert leaked["checks"]["toolNotAdvertised"] is False


FAKE_OPENCODE = r'''#!/usr/bin/env python3
import json, sys
from pathlib import Path

config = json.loads(Path("opencode.json").read_text())
options = config["plugins"][0]["options"]
mode = options["mode"]
prompt = sys.argv[-1]
full = ["edit", "execute", "glob", "grep", "question", "read", "shell", "skill",
        "subagent", "webfetch", "websearch", "write"]
allowed = ["edit", "execute", "glob", "grep", "read", "shell", "write"]
ids = allowed if mode == "allowlist" else full
cost = 0.0007 if mode == "allowlist" else 0.0010
tokens = 500 if mode == "allowlist" else 1000
events = [
    {"type": "step_start", "part": {"type": "step-start"}},
    {"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}},
    {"type": "tool_use", "part": {"tool": "edit", "state": {"status": "completed"}}},
    {"type": "tool_use", "part": {"tool": "shell", "state": {"status": "completed"}}},
    {"type": "step_finish", "part": {
        "type": "step-finish", "cost": cost,
        "tokens": {"input": tokens, "output": 20, "reasoning": 0,
                   "cache": {"read": 100, "write": 0}},
    }},
    {"type": "text", "part": {
        "type": "text", "text": "MISSING_SUBAGENT" if "subagent tool" in prompt else "DONE",
    }},
]
for event in events:
    print(json.dumps(event))

if "subagent tool" not in prompt:
    Path("probe.txt").write_text("beta\nHERMES_TOOL_PROBE\n")
    Path("real-shell.txt").write_text("real-shell-ok")

telemetry = Path(options["telemetryFile"])
entry = {"kind": "request", "mode": mode, "ids": ids,
         "count": len(ids), "serializedBytes": 7234 if mode == "allowlist" else 12904}
telemetry.write_text(json.dumps(entry) + "\n" + json.dumps(entry) + "\n")
'''


def test_run_probe_orchestrates_paired_and_omitted_arms_without_spend(tmp_path):
    fake = tmp_path / "opencode"
    fake.write_text(FAKE_OPENCODE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    output = tmp_path / "real-probe-output"
    result = run_probe(
        opencode=str(fake), output=output, samples=1, timeout=20,
    )
    assert result["comparison"]["ok"] is True
    assert result["omittedToolProbe"]["ok"] is True
    assert result["omittedToolProbe"]["observedReply"] == "MISSING_SUBAGENT"
    assert result["comparison"]["inputTokenDelta"] == -500
    assert (output / "summary.json").is_file()
    assert (output / "SUMMARY.md").is_file()


def test_boolean_numbers_and_malformed_telemetry_do_not_spoof_metrics():
    events = EVENTS.replace('"cost":0.1', '"cost":true').replace('"input":100', '"input":true')
    result = parse_events(events)
    assert result["cost"] == 0.2
    assert result["tokens"]["input"] == 50
    with pytest.raises(ValueError, match="telemetry"):
        parse_catalog_log('{"kind":"request","mode":"observe"} trailing\n')


def test_stale_real_shell_marker_cannot_spoof_a_reused_probe(tmp_path):
    fake_script = r'''#!/usr/bin/env python3
import json
from pathlib import Path
options = json.loads(Path("opencode.json").read_text())["plugins"][0]["options"]
ids = ["edit", "execute", "glob", "grep", "read", "shell", "write"]
entry = {"kind": "request", "mode": "allowlist", "ids": ids,
         "count": 7, "serializedBytes": 7234}
Path(options["telemetryFile"]).write_text(json.dumps(entry) + "\n")
'''
    fake = tmp_path / "opencode"
    fake.write_text(fake_script)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    (plugin_dir / "index.ts").write_text("// test fixture\n")
    project = tmp_path / "out" / "projects" / "sample-1-allowlist"
    project.mkdir(parents=True)
    (project / "real-shell.txt").write_text("real-shell-ok")
    result = _run_arm(
        binary=str(fake), model="deepseek/deepseek-flash", plugin_dir=plugin_dir,
        output=tmp_path / "out", sample=1, arm="allowlist",
        mode="allowlist", timeout=20,
    )
    assert result["taskSucceeded"] is False
    assert result["artifacts"]["shellContent"] == ""


def test_compare_requires_successful_tasks_and_consistent_catalogs():
    baseline = {
        "taskSucceeded": True,
        "catalog": {"count": 12, "serializedBytes": 13_600},
        "tokens": {"input": 150, "output": 20, "cacheRead": 40},
        "cost": 0.03, "steps": 5, "toolFailed": 0,
    }
    allowed = {
        "taskSucceeded": True,
        "catalog": {"count": 7, "serializedBytes": 7_640},
        "tokens": {"input": 120, "output": 18, "cacheRead": 30},
        "cost": 0.025, "steps": 5, "toolFailed": 0,
    }
    result = compare_probe_runs(baseline, allowed)
    assert result["ok"] is True
    assert result["inputTokenDelta"] == -30
    assert result["costDelta"] == pytest.approx(-0.005)
    assert result["schemaByteDelta"] == -5_960

    allowed["taskSucceeded"] = False
    failed = compare_probe_runs(baseline, allowed)
    assert failed["ok"] is False
    assert failed["checks"]["allowlistTaskSucceeded"] is False
