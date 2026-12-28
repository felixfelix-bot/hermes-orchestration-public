"""Disposable, credential-free OpenCode tool-catalog experiment (T4a).

Runs four fresh standalone OpenCode sessions against a loopback-only synthetic
OpenAI-compatible endpoint:

    baseline-before -> observe -> allowlist -> baseline-after

It records the request payloads outside Git, checks that observation is a no-op,
that the allowlist removes only unlisted definitions, and that unloading the
plugin restores the baseline catalog.

This proves the *mechanism*. It is not a model-cost benchmark: schema bytes are
not provider-billed tokens. Use the opt-in `--run` command; importing/tests never
starts OpenCode or contacts the network.

    python3 -m scripts.eval.hermes_tool_budget_trial --run
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PLUGIN = ROOT / "state" / "opencode" / "plugins" / "hermes-tool-budget"
DEFAULT_OUTPUT = Path("/tmp/opencode/hermes-tool-budget-trial")
TRIAL_MARKER = "HERMES-TOOL-BUDGET-CATALOG-PROBE"
TRIAL_PROMPT = f"{TRIAL_MARKER}\nReply exactly OK. Do not call any tools."
TOOL_TASK_MARKER = "HERMES-TOOL-BUDGET-TOOL-PROBE"
TOOL_TASK_PROMPT = f"{TOOL_TASK_MARKER}\nExercise the reviewed fixture."
ALLOW = ("read", "glob", "grep", "edit", "write", "shell")
REQUIRED_TOOLS = ("execute",)
TOOL_TASK = (
    {"name": "write", "arguments": {
        "path": "probe.txt", "content": "alpha\nHERMES_TOOL_PROBE\n",
    }},
    {"name": "read", "arguments": {"path": "probe.txt"}},
    {"name": "grep", "arguments": {
        "pattern": "HERMES_TOOL_PROBE", "path": "probe.txt", "literal": True,
    }},
    {"name": "glob", "arguments": {"pattern": "*.txt", "path": "."}},
    {"name": "edit", "arguments": {
        "path": "probe.txt", "oldString": "alpha", "newString": "beta",
    }},
    {"name": "shell", "arguments": {
        "command": "printf shell-ok > shell.txt", "workdir": ".", "timeout": 10_000,
    }},
)
FAKE_ENV_NAME = "HERMES_TOOL_BUDGET_LOCAL_KEY"
FAKE_ENV_VALUE = "local-only-not-a-credential"


class TrialError(ValueError):
    """An experiment precondition or post-condition failed."""


def _tool_names(tools: Any) -> list[str]:
    if not isinstance(tools, list):
        return []
    names: set[str] = set()
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        function = tool.get("function")
        if not isinstance(name, str) and isinstance(function, dict):
            name = function.get("name")
        if isinstance(name, str) and name:
            names.add(name)
    return sorted(names)


def catalog_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Summarize only structure, never prompts, arguments, or headers."""
    tools = payload.get("tools")
    names = _tool_names(tools)
    try:
        serialized_bytes = len(
            json.dumps(tools, separators=(",", ":"), ensure_ascii=False).encode()
        ) if isinstance(tools, list) else 0
    except (TypeError, ValueError):
        serialized_bytes = 0
    return {"names": names, "count": len(names), "serializedBytes": serialized_bytes}


def _text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            text = part.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def extract_tool_evidence(
    payloads: Iterable[dict[str, Any]]
) -> dict[str, dict[str, str]]:
    """Map tool result IDs to their requested name and text output."""
    payloads = list(payloads)
    names: dict[str, str] = {}
    for payload in payloads:
        messages = payload.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            for call in message.get("tool_calls") or []:
                if not isinstance(call, dict):
                    continue
                call_id = call.get("id")
                function = call.get("function")
                name = function.get("name") if isinstance(function, dict) else None
                if isinstance(call_id, str) and isinstance(name, str):
                    names[call_id] = name
    evidence: dict[str, dict[str, str]] = {}
    for payload in payloads:
        messages = payload.get("messages")
        if not isinstance(messages, list):
            continue
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "tool":
                continue
            call_id = message.get("tool_call_id")
            if call_id not in names or call_id in evidence:
                continue
            evidence[call_id] = {
                "name": names[call_id],
                "content": _text_content(message.get("content")),
            }
    return evidence


def select_catalog_payload(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Select the one marked agent request, ignoring title/auxiliary requests."""
    selected = []
    for record in records:
        payload = record.get("payload")
        if not isinstance(payload, dict) or not isinstance(payload.get("tools"), list):
            continue
        try:
            encoded = json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError):
            continue
        if TRIAL_MARKER in encoded:
            selected.append(payload)
    if len(selected) != 1:
        raise TrialError(
            f"expected exactly one marked catalog request, found {len(selected)}"
        )
    return selected[0]


def build_config(
    base_url: str,
    plugin_dir: str | Path,
    mode: str | None,
    allow: Iterable[str] = ALLOW,
) -> dict[str, Any]:
    """Build a self-contained trial config. Plugin loading is always opt-in."""
    plugins: list[Any] = []
    if mode is not None:
        if mode not in {"observe", "allowlist"}:
            raise ValueError(f"unsupported trial mode: {mode}")
        plugins.append({
            "package": str(Path(plugin_dir).resolve()),
            "options": {"mode": mode, "allow": list(allow)},
        })
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": "synthetic/catalog",
        "default_agent": "build",
        "update": "disable",
        "compaction": {"auto": False},
        "plugins": plugins,
        "providers": {
            "synthetic": {
                "name": "Loopback catalog recorder",
                "env": [FAKE_ENV_NAME],
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {
                    "baseURL": base_url,
                    "encoding": "none",
                    "timeout": 30_000,
                    "headerTimeout": 10_000,
                    "chunkTimeout": 10_000,
                },
                "models": {
                    "catalog": {
                        "name": "Catalog probe",
                        "capabilities": {
                            "tools": True,
                            "input": ["text"],
                            "output": ["text"],
                        },
                        "limit": {"context": 32_768, "output": 1_024},
                    }
                },
            }
        },
    }


def sandbox_env(root: Path, inherited: dict[str, str] | None = None) -> dict[str, str]:
    """Return a minimal child environment with no live provider credentials."""
    source = os.environ if inherited is None else inherited
    allowed = (
        "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "TMPDIR",
        "USER", "LOGNAME", "SHELL",
    )
    env = {key: source[key] for key in allowed if source.get(key)}
    root = root.resolve()
    home = root / "home"
    xdg = root / "xdg"
    for path in (
        home, xdg / "config", xdg / "data", xdg / "state", xdg / "cache",
        xdg / "runtime", root / "tmp",
    ):
        path.mkdir(parents=True, exist_ok=True)
    try:
        (xdg / "runtime").chmod(0o700)
    except OSError:
        pass
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(xdg / "config"),
        "XDG_DATA_HOME": str(xdg / "data"),
        "XDG_STATE_HOME": str(xdg / "state"),
        "XDG_CACHE_HOME": str(xdg / "cache"),
        "XDG_RUNTIME_DIR": str(xdg / "runtime"),
        "TMPDIR": str(root / "tmp"),
        FAKE_ENV_NAME: FAKE_ENV_VALUE,
        "OPENCODE_DISABLE_FREE_MODELS": "1",
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    })
    return env


def evaluate_trial(
    summaries: dict[str, dict[str, Any]], allow: Iterable[str] = ALLOW
) -> dict[str, Any]:
    """Fail closed unless observe, pruning, and rollback are all evidenced."""
    required = ("baseline-before", "observe", "allowlist", "baseline-after")
    missing = [name for name in required if name not in summaries]
    if missing:
        raise ValueError(f"missing trial conditions: {', '.join(missing)}")
    before = summaries["baseline-before"]
    observe = summaries["observe"]
    allowed = summaries["allowlist"]
    after = summaries["baseline-after"]
    baseline_names = set(before["names"])
    expected_names = sorted(
        (set(allow) & baseline_names) | (set(REQUIRED_TOOLS) & baseline_names)
    )
    checks = {
        "baselineNonempty": before["count"] > 0,
        "observeMatchesBaseline": (
            observe["names"] == before["names"]
            and observe["serializedBytes"] == before["serializedBytes"]
        ),
        "allowlistExact": allowed["names"] == expected_names,
        "allowlistSmaller": (
            allowed["count"] < before["count"]
            and allowed["serializedBytes"] < before["serializedBytes"]
        ),
        "rollbackMatchesBaseline": (
            after["names"] == before["names"]
            and after["serializedBytes"] == before["serializedBytes"]
        ),
    }
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        raise ValueError("trial checks failed: " + ", ".join(failed))
    return {
        "ok": True,
        "checks": checks,
        "baselineTools": before["count"],
        "allowlistTools": allowed["count"],
        "removed": sorted(baseline_names - set(allowed["names"])),
        "baselineBytes": before["serializedBytes"],
        "allowlistBytes": allowed["serializedBytes"],
        "savedBytes": before["serializedBytes"] - allowed["serializedBytes"],
    }


@dataclass
class RecordingEndpoint:
    """Threaded loopback OpenAI-compatible endpoint with no external credential."""

    output: Path
    records: list[dict[str, Any]] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _condition: str = "unassigned"
    _server: ThreadingHTTPServer | None = None

    def set_condition(self, condition: str) -> None:
        with self._lock:
            self._condition = condition

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise TrialError("recording endpoint is not started")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def start(self) -> None:
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "HermesCatalogProbe/1.0"

            def log_message(self, *_args: Any) -> None:
                return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, separators=(",", ":")).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802 - stdlib API
                path = urllib.parse.urlsplit(self.path).path
                if path in {"/health", "/v1/health"}:
                    self._send_json(200, {"status": "ok"})
                elif path == "/v1/models":
                    self._send_json(200, {
                        "object": "list",
                        "data": [{"id": "catalog", "object": "model",
                                  "created": 0, "owned_by": "synthetic"}],
                    })
                else:
                    self._send_json(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:  # noqa: N802 - stdlib API
                path = urllib.parse.urlsplit(self.path).path
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if length <= 0 or length > 32 * 1024 * 1024:
                    self._send_json(400, {"error": {"message": "bad content length"}})
                    return
                try:
                    payload = json.loads(self.rfile.read(length))
                except (ValueError, UnicodeDecodeError):
                    self._send_json(400, {"error": {"message": "invalid json"}})
                    return
                if not isinstance(payload, dict):
                    self._send_json(400, {"error": {"message": "object required"}})
                    return

                with endpoint._lock:
                    sequence = len(endpoint.records)
                    condition = endpoint._condition
                    occurrence = sum(
                        1 for record in endpoint.records
                        if record["condition"] == condition
                        and record["path"].endswith("/chat/completions")
                    )
                    endpoint.records.append({
                        "condition": condition,
                        "sequence": sequence,
                        "path": path,
                        "receivedAt": datetime.now(timezone.utc).isoformat(),
                        "payload": payload,
                    })
                    raw = endpoint.output / "requests" / condition / f"{sequence:03d}.json"
                    raw.parent.mkdir(parents=True, exist_ok=True)
                    raw.write_text(json.dumps(payload, indent=2, ensure_ascii=False))

                if path.endswith("/chat/completions"):
                    endpoint._chat(self, payload, condition, occurrence)
                elif path.endswith("/responses"):
                    endpoint._responses(self, payload)
                else:
                    self._send_json(404, {"error": {"message": "not found"}})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @staticmethod
    def _sse(handler: BaseHTTPRequestHandler, events: list[dict[str, Any]]) -> None:
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        body += "data: [DONE]\n\n"
        data = body.encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _chat(
        self,
        handler: BaseHTTPRequestHandler,
        payload: dict[str, Any],
        condition: str,
        occurrence: int,
    ) -> None:
        model = payload.get("model", "catalog")
        now = int(time.time())
        if condition == "allowlist-tool-task" and occurrence < len(TOOL_TASK):
            step = TOOL_TASK[occurrence]
            call = {
                "index": 0,
                "id": f"call_hermes_probe_{occurrence + 1}",
                "type": "function",
                "function": {
                    "name": step["name"],
                    "arguments": json.dumps(step["arguments"]),
                },
            }
            self._sse(handler, [
                {
                    "id": "chatcmpl-hermes-probe", "object": "chat.completion.chunk",
                    "created": now, "model": model,
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "tool_calls": [call]},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl-hermes-probe", "object": "chat.completion.chunk",
                    "created": now, "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            ])
            return
        if payload.get("stream"):
            events = [
                {
                    "id": "chatcmpl-hermes-probe", "object": "chat.completion.chunk",
                    "created": now, "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"},
                                 "finish_reason": None}],
                },
                {
                    "id": "chatcmpl-hermes-probe", "object": "chat.completion.chunk",
                    "created": now, "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            ]
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
            body += "data: [DONE]\n\n"
            data = body.encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        handler._send_json(200, {
            "id": "chatcmpl-hermes-probe", "object": "chat.completion",
            "created": now, "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "OK"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    @staticmethod
    def _responses(handler: BaseHTTPRequestHandler, payload: dict[str, Any]) -> None:
        model = payload.get("model", "catalog")
        now = int(time.time())
        response = {
            "id": "resp-hermes-probe", "object": "response", "created_at": now,
            "status": "completed", "model": model,
            "output": [{
                "id": "msg-hermes-probe", "type": "message", "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "OK", "annotations": []}],
            }],
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }
        if payload.get("stream"):
            events = [
                ("response.created", {"type": "response.created",
                                      "response": {**response, "status": "in_progress",
                                                   "output": []}}),
                ("response.output_text.delta", {"type": "response.output_text.delta",
                                                "item_id": "msg-hermes-probe",
                                                "output_index": 0, "content_index": 0,
                                                "delta": "OK"}),
                ("response.completed", {"type": "response.completed",
                                        "response": response}),
            ]
            data = "".join(
                f"event: {name}\ndata: {json.dumps(event)}\n\n" for name, event in events
            ).encode()
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Cache-Control", "no-cache")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
            return
        handler._send_json(200, response)

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def validate_tool_task(
    project: Path, records: list[dict[str, Any]]
) -> dict[str, Any]:
    """Prove every reviewed core tool can still execute in the allowlist arm."""
    payloads = [
        record["payload"] for record in records
        if record["condition"] == "allowlist-tool-task"
    ]
    evidence = extract_tool_evidence(payloads)
    results = list(evidence.values())
    observed = [result["name"] for result in results]
    expected = [step["name"] for step in TOOL_TASK]
    contents = {
        result["name"]: result["content"]
        for result in results
    }
    artifacts = {
        "probe": (project / "probe.txt").read_text()
        if (project / "probe.txt").is_file() else "",
        "shell": (project / "shell.txt").read_text()
        if (project / "shell.txt").is_file() else "",
    }
    checks = {
        "allToolsRanExactlyOnce": observed == expected,
        "readReturnedFixture": "HERMES_TOOL_PROBE" in contents.get("read", ""),
        "grepFoundFixture": "HERMES_TOOL_PROBE" in contents.get("grep", ""),
        "globFoundFixture": "probe.txt" in contents.get("glob", ""),
        "writeThenEditChangedArtifact": artifacts["probe"] == "beta\nHERMES_TOOL_PROBE\n",
        "shellCreatedArtifact": artifacts["shell"] == "shell-ok",
    }
    failed = [name for name, ok in checks.items() if not ok]
    if failed:
        raise TrialError("tool-task checks failed: " + ", ".join(failed))
    return {
        "ok": True,
        "toolNames": observed,
        "checks": checks,
        "artifacts": {
            "probeContent": artifacts["probe"],
            "shellContent": artifacts["shell"],
        },
    }


def _opencode_binary(explicit: str | None) -> str:
    candidate = explicit or os.environ.get("OPENCODE_BIN") or "opencode"
    if "/" in candidate:
        path = Path(candidate).expanduser()
        if not path.is_file():
            raise TrialError(f"OpenCode binary not found: {path}")
        return str(path)
    found = shutil.which(candidate)
    if not found:
        raise TrialError(f"OpenCode binary not found on PATH: {candidate}")
    return found


def _safe_output(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        raise TrialError("trial output must stay outside the Git worktree")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def run_trial(
    *,
    opencode: str | None = None,
    plugin_dir: Path = DEFAULT_PLUGIN,
    output: Path | None = None,
    timeout: int = 90,
) -> dict[str, Any]:
    binary = _opencode_binary(opencode)
    if not (plugin_dir / "index.ts").is_file():
        raise TrialError(f"trial plugin not found: {plugin_dir}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if output is None:
        DEFAULT_OUTPUT.mkdir(parents=True, exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix=f"{stamp}-", dir=str(DEFAULT_OUTPUT)))
    output = _safe_output(output)
    env = sandbox_env(output)
    endpoint = RecordingEndpoint(output)
    endpoint.start()

    conditions = (
        ("baseline-before", None, TRIAL_PROMPT),
        ("observe", "observe", TRIAL_PROMPT),
        ("allowlist", "allowlist", TRIAL_PROMPT),
        ("baseline-after", None, TRIAL_PROMPT),
        ("allowlist-tool-task", "allowlist", TOOL_TASK_PROMPT),
    )
    summaries: dict[str, dict[str, Any]] = {}
    runs: list[dict[str, Any]] = []
    tool_execution: dict[str, Any] | None = None
    try:
        for condition, mode, prompt in conditions:
            endpoint.set_condition(condition)
            project = output / "projects" / condition
            project.mkdir(parents=True, exist_ok=True)
            (project / "README.txt").write_text("Disposable catalog-probe fixture.\n")
            config = build_config(endpoint.base_url, plugin_dir, mode)
            (project / "opencode.json").write_text(json.dumps(config, indent=2) + "\n")
            command = [
                binary, "run", "--standalone", "--print-logs",
                "--log-level", "info", "--auto", "--archived",
                "--title", f"Hermes tool budget {condition}",
                "--format", "json", "--model", "synthetic/catalog",
                prompt,
            ]
            started = time.monotonic()
            timed_out = False
            try:
                completed = subprocess.run(
                    command, cwd=project, env=env, text=True,
                    capture_output=True, timeout=timeout, check=False,
                )
                returncode = completed.returncode
                stdout, stderr = completed.stdout, completed.stderr
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                returncode = 124
                stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
                stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            duration_ms = round((time.monotonic() - started) * 1000)
            logs = output / "logs"
            logs.mkdir(parents=True, exist_ok=True)
            (logs / f"{condition}.stdout.log").write_text(stdout or "")
            (logs / f"{condition}.stderr.log").write_text(stderr or "")
            run = {
                "condition": condition,
                "mode": mode or "disabled",
                "returnCode": returncode,
                "timedOut": timed_out,
                "durationMs": duration_ms,
                "command": shlex.join(
                    command[:command.index(prompt)] + ["<fixed-prompt>"]
                ),
                "stdoutLog": str(logs / f"{condition}.stdout.log"),
                "stderrLog": str(logs / f"{condition}.stderr.log"),
            }
            runs.append(run)
            if returncode != 0:
                raise TrialError(
                    f"{condition} failed with rc={returncode}"
                    f"{' (timeout)' if timed_out else ''}; see {run['stderrLog']}"
                )
            condition_records = [
                record for record in endpoint.records
                if record["condition"] == condition
            ]
            if condition == "allowlist-tool-task":
                tool_execution = validate_tool_task(project, endpoint.records)
                run["toolExecution"] = tool_execution
            else:
                payload = select_catalog_payload(condition_records)
                summary = catalog_summary(payload)
                summaries[condition] = summary
                run["request"] = summary
    finally:
        endpoint.close()

    if tool_execution is None:
        raise TrialError("allowlist tool-task condition did not complete")
    verdict = evaluate_trial(summaries)
    verdict["toolExecution"] = tool_execution
    result = {
        "schemaVersion": 1,
        "kind": "native-tool-budget-mechanism-proof",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "pluginDir": str(plugin_dir.resolve()),
        "allow": list(ALLOW),
        "conditions": summaries,
        "runs": runs,
        "verdict": verdict,
        "toolExecution": tool_execution,
        "limits": [
            "Synthetic endpoint; no real model and no provider bill.",
            "Schema-byte change is a mechanism metric, not a token or cost saving.",
            "Core-tool execution is scripted; model tool choice and omitted-tool behavior "
            "require the separate real-model probe.",
        ],
    }
    (output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
    (output / "SUMMARY.md").write_text(
        "\n".join([
            "# Native tool-budget mechanism proof",
            "",
            f"- baseline tools: {verdict['baselineTools']}",
            f"- allowlist tools: {verdict['allowlistTools']}",
            f"- removed: {', '.join(verdict['removed']) or '(none)'}",
            f"- serialized tool-definition bytes: {verdict['baselineBytes']} -> "
            f"{verdict['allowlistBytes']} (saved {verdict['savedBytes']})",
            "- observation matched baseline and rollback matched baseline",
            f"- reviewed core tools executed: "
            f"{', '.join(verdict['toolExecution']['toolNames'])}",
            "",
            "This is synthetic mechanism evidence, not provider-billed token savings.",
            "",
        ])
    )
    return {**result, "outputDir": str(output)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true",
                        help="start the disposable OpenCode catalog and tool-task sessions")
    parser.add_argument("--opencode", help="OpenCode binary (default: $OPENCODE_BIN or PATH)")
    parser.add_argument("--plugin-dir", type=Path, default=DEFAULT_PLUGIN)
    parser.add_argument("--output", type=Path,
                        help="result directory outside Git (default: fresh /tmp/opencode path)")
    parser.add_argument("--timeout", type=int, default=90,
                        help="wall-clock seconds per condition (default: 90)")
    args = parser.parse_args(argv)
    if not args.run:
        parser.error("refusing to run implicitly; pass --run")
    try:
        result = run_trial(
            opencode=args.opencode, plugin_dir=args.plugin_dir,
            output=args.output, timeout=args.timeout,
        )
    except (TrialError, OSError, ValueError) as exc:
        print(f"TRIAL_FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"TRIAL_OK {json.dumps(result['verdict'], sort_keys=True)}")
    print(f"RESULT_DIR {result['outputDir']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
