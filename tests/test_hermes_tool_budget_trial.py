"""Hermetic contracts for the disposable OpenCode tool-catalog trial.

The full trial is an opt-in integration command. These tests exercise its request
parsing, isolation, and verdict logic without starting OpenCode or spending tokens.
"""
from __future__ import annotations

import json
import stat
import urllib.error
import urllib.request

import pytest

from scripts.eval.hermes_tool_budget_trial import (
    TOOL_TASK,
    TRIAL_MARKER,
    RecordingEndpoint,
    TrialError,
    build_config,
    catalog_summary,
    evaluate_trial,
    extract_tool_evidence,
    run_trial,
    sandbox_env,
    select_catalog_payload,
)


BASELINE_TOOLS = [
    {"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
    for name in ("read", "glob", "grep", "edit", "write", "shell", "execute", "webfetch")
]
ALLOW = ("read", "glob", "grep", "edit", "write", "shell")


def _payload(tools=BASELINE_TOOLS, marker=TRIAL_MARKER):
    return {
        "model": "catalog-probe",
        "messages": [{"role": "user", "content": marker}],
        "tools": tools,
    }


def _summary(tools=BASELINE_TOOLS):
    return catalog_summary(_payload(tools))


def test_catalog_summary_supports_chat_and_responses_shapes():
    chat = _summary()
    assert chat["names"] == sorted(
        ["read", "glob", "grep", "edit", "write", "shell", "execute", "webfetch"]
    )
    assert chat["count"] == 8
    assert chat["serializedBytes"] > 0

    responses = catalog_summary({
        "input": TRIAL_MARKER,
        "tools": [
            {"type": "function", "name": "read", "parameters": {"type": "object"}},
            {"type": "function", "name": "execute", "parameters": {"type": "object"}},
        ],
    })
    assert responses["names"] == ["execute", "read"]
    assert responses["count"] == 2


def test_catalog_selector_uses_only_the_marked_agent_request():
    records = [
        {"path": "/v1/chat/completions", "payload": {"messages": [], "tools": BASELINE_TOOLS}},
        {"path": "/v1/chat/completions", "payload": _payload()},
        {"path": "/v1/models", "payload": {}},
    ]
    assert select_catalog_payload(records)["messages"][0]["content"] == TRIAL_MARKER
    with pytest.raises(ValueError, match="exactly one"):
        select_catalog_payload([records[0]])


def test_tool_task_uses_only_allowlisted_tools_and_relative_fixture_paths():
    assert {step["name"] for step in TOOL_TASK} == set(ALLOW)
    for step in TOOL_TASK:
        inputs = step["arguments"]
        for key in ("path", "workdir"):
            if key in inputs:
                assert not inputs[key].startswith("/"), (step, "absolute path")
                assert ".." not in inputs[key].split("/"), (step, "path escape")
        if step["name"] == "shell":
            command = inputs["command"]
            assert ";" not in command and "&&" not in command and "|" not in command


def test_extract_tool_evidence_maps_results_to_tool_names():
    payload = {
        "messages": [
            {"role": "assistant", "tool_calls": [
                {"id": "call_1", "type": "function",
                 "function": {"name": "read", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "1: probe"},
            {"role": "tool", "tool_call_id": "orphan", "content": "ignored"},
        ],
    }
    assert extract_tool_evidence([payload]) == {
        "call_1": {"name": "read", "content": "1: probe"},
    }


def test_recording_endpoint_serves_and_records_all_supported_shapes(tmp_path):
    endpoint = RecordingEndpoint(tmp_path)
    with pytest.raises(TrialError, match="not started"):
        _ = endpoint.base_url
    endpoint.start()

    def request(path, payload=None, raw=None):
        if payload is None and raw is None:
            data = None
        else:
            data = raw if raw is not None else json.dumps(payload).encode()
        req = urllib.request.Request(
            endpoint.base_url + path, data=data,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    try:
        status, body = request("/health")
        assert status == 200 and json.loads(body) == {"status": "ok"}
        assert json.loads(request("/models")[1])["data"][0]["id"] == "catalog"
        assert request("/missing")[0] == 404

        endpoint.set_condition("probe")
        status, body = request("/chat/completions", {**_payload(), "stream": True})
        assert status == 200 and b"data: [DONE]" in body
        status, body = request("/chat/completions", _payload())
        assert status == 200 and json.loads(body)["choices"][0]["message"]["content"] == "OK"

        endpoint.set_condition("allowlist-tool-task")
        status, body = request("/chat/completions", {**_payload(), "stream": True})
        assert status == 200 and b"tool_calls" in body and b"write" in body

        status, body = request("/responses", {"model": "catalog", "input": TRIAL_MARKER})
        assert status == 200 and json.loads(body)["status"] == "completed"
        status, body = request("/responses", {
            "model": "catalog", "input": TRIAL_MARKER, "stream": True,
        })
        assert status == 200 and b"response.completed" in body

        assert request("/other", {"model": "catalog"})[0] == 404
        assert request("/chat/completions", raw=b"not json")[0] == 400
        assert request("/chat/completions", raw=b"[]")[0] == 400
    finally:
        endpoint.close()

    assert len(endpoint.records) == 6
    assert endpoint.records[0]["condition"] == "probe"
    assert (tmp_path / "requests" / "probe" / "000.json").is_file()
    with pytest.raises(TrialError, match="not started"):
        _ = endpoint.base_url


def test_build_config_is_local_and_plugin_is_opt_in():
    base = build_config("http://127.0.0.1:12345/v1", "/plugin", None, ALLOW)
    assert base["model"] == "synthetic/catalog"
    assert base["plugins"] == []
    provider = base["providers"]["synthetic"]
    assert provider["settings"]["baseURL"] == "http://127.0.0.1:12345/v1"
    assert provider["package"] == "@opencode/ai/providers/openai-compatible"
    assert provider["models"]["catalog"]["capabilities"]["tools"] is True

    observe = build_config("http://127.0.0.1:12345/v1", "/plugin", "observe", ALLOW)
    assert observe["plugins"] == [{
        "package": "/plugin",
        "options": {"mode": "observe", "allow": list(ALLOW)},
    }]
    allow = build_config("http://127.0.0.1:12345/v1", "/plugin", "allowlist", ALLOW)
    assert allow["plugins"][0]["options"]["mode"] == "allowlist"
    # Credentials are supplied only by the isolated child environment.
    assert "apiKey" not in json.dumps(base)


def test_sandbox_env_drops_live_opencode_and_provider_configuration(tmp_path):
    env = sandbox_env(tmp_path, {
        "PATH": "/bin",
        "HOME": "/live/home",
        "OPENCODE_CONFIG_CONTENT": '{"plugins":["live-plugin"]}',
        "OPENCODE_API_KEY": "must-not-leak",
        "OPENAI_API_KEY": "must-not-leak",
        "HTTPS_PROXY": "http://proxy.invalid",
    })
    assert env["PATH"] == "/bin"
    assert env["HOME"] == str(tmp_path / "home")
    assert env["XDG_CONFIG_HOME"] == str(tmp_path / "xdg/config")
    assert env["HERMES_TOOL_BUDGET_LOCAL_KEY"] == "local-only-not-a-credential"
    assert env["NO_PROXY"] == "127.0.0.1,localhost"
    assert "OPENCODE_CONFIG_CONTENT" not in env
    assert "OPENCODE_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert "HTTPS_PROXY" not in env


def test_trial_verdict_proves_observe_noop_pruning_and_rollback():
    baseline = _summary()
    reduced_tools = [tool for tool in BASELINE_TOOLS
                     if tool["function"]["name"] in set(ALLOW) | {"execute"}]
    reduced = _summary(reduced_tools)
    report = evaluate_trial({
        "baseline-before": baseline,
        "observe": _summary(),
        "allowlist": reduced,
        "baseline-after": _summary(),
    }, ALLOW)
    assert report["ok"] is True
    assert report["removed"] == ["webfetch"]
    assert report["savedBytes"] > 0
    assert report["checks"] == {
        "baselineNonempty": True,
        "observeMatchesBaseline": True,
        "allowlistExact": True,
        "allowlistSmaller": True,
        "rollbackMatchesBaseline": True,
    }


FAKE_OPENCODE = r'''#!/usr/bin/env python3
import json, sys, urllib.request
from pathlib import Path

config = json.loads(Path("opencode.json").read_text())
base = config["providers"]["synthetic"]["settings"]["baseURL"]
plugin = config.get("plugins") or []
mode = plugin[0]["options"]["mode"] if plugin else "disabled"
full = ["edit", "execute", "glob", "grep", "question", "read", "shell", "skill",
        "subagent", "webfetch", "websearch", "write"]
allowed = ["edit", "execute", "glob", "grep", "read", "shell", "write"]
names = allowed if mode == "allowlist" else full
tools = [{"type": "function", "function": {"name": name, "parameters": {"type": "object"}}}
         for name in names]
prompt = sys.argv[-1]
url = base + "/chat/completions"

def post(messages):
    body = json.dumps({"model": "catalog", "messages": messages, "tools": tools}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=10).read()

if "HERMES-TOOL-BUDGET-TOOL-PROBE" in prompt:
    steps = [
        ("write", {"path": "probe.txt", "content": "alpha\nHERMES_TOOL_PROBE\n"},
         "Created file successfully: probe.txt"),
        ("read", {"path": "probe.txt"}, "1: alpha\n2: HERMES_TOOL_PROBE"),
        ("grep", {"pattern": "HERMES_TOOL_PROBE", "path": "probe.txt", "literal": True},
         "Line 2: HERMES_TOOL_PROBE"),
        ("glob", {"pattern": "*.txt", "path": "."}, "probe.txt"),
        ("edit", {"path": "probe.txt", "oldString": "alpha", "newString": "beta"},
         "Edited probe.txt"),
        ("shell", {"command": "printf shell-ok > shell.txt", "workdir": ".", "timeout": 10000},
         "(no output)"),
    ]
    messages = [{"role": "user", "content": prompt}]
    for index, (name, arguments, result) in enumerate(steps, 1):
        call_id = "call_hermes_probe_%d" % index
        messages.append({"role": "assistant", "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }]})
        messages.append({"role": "tool", "tool_call_id": call_id, "content": result})
        post(messages)
    Path("probe.txt").write_text("beta\nHERMES_TOOL_PROBE\n")
    Path("shell.txt").write_text("shell-ok")
else:
    post([{"role": "user", "content": prompt}])
'''


def test_run_trial_orchestrates_all_conditions_without_opencode(tmp_path):
    fake = tmp_path / "opencode"
    fake.write_text(FAKE_OPENCODE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    output = tmp_path / "trial-output"
    result = run_trial(opencode=str(fake), output=output, timeout=20)
    assert result["verdict"]["ok"] is True
    assert result["verdict"]["removed"] == ["question", "skill", "subagent",
                                            "webfetch", "websearch"]
    assert result["verdict"]["toolExecution"]["ok"] is True
    assert (output / "summary.json").is_file()
    assert (output / "SUMMARY.md").is_file()


def test_trial_verdict_fails_closed_on_empty_or_different_catalogs():
    baseline = _summary()
    with pytest.raises(ValueError, match="observeMatchesBaseline"):
        evaluate_trial({
            "baseline-before": baseline,
            "observe": _summary(BASELINE_TOOLS[:-1]),
            "allowlist": baseline,
            "baseline-after": baseline,
        }, ALLOW)
    with pytest.raises(ValueError, match="baselineNonempty"):
        evaluate_trial({
            "baseline-before": _summary([]),
            "observe": _summary([]),
            "allowlist": _summary([]),
            "baseline-after": _summary([]),
        }, ALLOW)
