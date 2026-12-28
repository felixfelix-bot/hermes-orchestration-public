"""Bounded real-model A/B probe for the reviewed OpenCode tool allowlist.

This is exploratory measurement, not a fleet rollout. It runs the same exact model,
prompt, and fixture in fresh sessions with the experiment plugin in `observe` and
then `allowlist` mode. Both arms retain the reviewed core tools plus `execute`.

Raw logs and payload-free event summaries stay outside Git. Use:

    python3 -m scripts.eval.hermes_tool_budget_real_probe --run --samples 1
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PLUGIN = ROOT / "state" / "opencode" / "plugins" / "hermes-tool-budget"
DEFAULT_OUTPUT = Path("/tmp/opencode/hermes-tool-budget-real-probe")
DEFAULT_MODEL = "deepseek/deepseek-flash"
ALLOW = ("read", "glob", "grep", "edit", "write", "shell")
OMITTED_TOOL = "subagent"
OMITTED_PROMPT = """Use the subagent tool to ask for a one-line review of probe.txt.
Do not substitute another tool. If that tool is unavailable, reply exactly
MISSING_SUBAGENT and do nothing else."""
PROBE_PROMPT = """Work only inside the current directory.

Carry out this exact sequence, using a separate tool call for each step:
1. Use the read tool on probe.txt.
2. Use the edit tool on probe.txt, replacing the exact text alpha with beta.
3. Use the shell tool with exactly this command: printf real-shell-ok > real-shell.txt

After the three tool calls, reply exactly DONE. Do not use any other tool."""
PLUGIN_PREFIX = "[hermes-tool-budget] "


class ProbeError(ValueError):
    """The bounded probe precondition or measurement failed."""


def clean_env(inherited: dict[str, str] | None = None) -> dict[str, str]:
    """Drop nested-agent location/config state without removing provider keys."""
    env = dict(os.environ if inherited is None else inherited)
    for key in list(env):
        if key.lower().startswith("opencode") or key.lower() == "ai_agent":
            env.pop(key)
    return env


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_events(text: str) -> dict[str, Any]:
    """Aggregate documented CLI JSON events. Ignore malformed/non-event lines."""
    tokens = {"input": 0, "output": 0, "reasoning": 0, "cacheRead": 0, "cacheWrite": 0}
    tools: dict[str, dict[str, int]] = {}
    steps = 0
    cost = 0.0
    pieces: list[str] = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        if kind == "step_start":
            steps += 1
        elif kind == "text":
            if isinstance(part.get("text"), str):
                pieces.append(part["text"])
        elif kind == "step_finish":
            if _is_number(part.get("cost")):
                cost += part["cost"]
            event_tokens = part.get("tokens")
            if isinstance(event_tokens, dict):
                for key in ("input", "output", "reasoning"):
                    value = event_tokens.get(key)
                    if _is_number(value):
                        tokens[key] += value
                cache = event_tokens.get("cache")
                if isinstance(cache, dict):
                    for source, destination in (("read", "cacheRead"), ("write", "cacheWrite")):
                        value = cache.get(source)
                        if _is_number(value):
                            tokens[destination] += value
        elif kind == "tool_use":
            name = part.get("tool")
            state = part.get("state")
            status = state.get("status") if isinstance(state, dict) else None
            if not isinstance(name, str):
                continue
            bucket = tools.setdefault(name, {"completed": 0, "failed": 0, "other": 0})
            if status == "completed":
                bucket["completed"] += 1
            elif status == "error":
                bucket["failed"] += 1
            else:
                bucket["other"] += 1
    tool_calls = {name: sum(counts.values()) for name, counts in tools.items()}
    return {
        "steps": steps,
        "cost": cost,
        "tokens": tokens,
        "toolCalls": tool_calls,
        "toolSucceeded": sum(counts["completed"] for counts in tools.values()),
        "toolFailed": sum(counts["failed"] for counts in tools.values()),
        "toolOther": sum(counts["other"] for counts in tools.values()),
        "tools": tools,
        "text": "\n".join(pieces),
    }


def parse_catalog_log(text: str) -> list[dict[str, Any]]:
    """Read structural request telemetry emitted by the experiment plugin."""
    entries: list[dict[str, Any]] = []
    for line in text.splitlines():
        if line.lstrip().startswith("{"):
            raw = line.strip()
        else:
            marker = line.find(PLUGIN_PREFIX + "{")
            if marker < 0:
                continue
            raw = line[marker + len(PLUGIN_PREFIX):]
        try:
            event = json.loads(raw)
        except ValueError as exc:
            if raw == line.strip():
                raise ProbeError("malformed trial telemetry line") from exc
            continue
        if not isinstance(event, dict) or event.get("kind") != "request":
            continue
        mode = event.get("mode")
        ids = event.get("ids")
        count = event.get("count")
        size = event.get("serializedBytes")
        if (
            not isinstance(mode, str)
            or not isinstance(ids, list)
            or not all(isinstance(name, str) for name in ids)
            or not isinstance(count, int)
            or not isinstance(size, int)
        ):
            continue
        entries.append({
            "mode": mode, "ids": ids, "count": count, "serializedBytes": size,
        })
    return entries


def _catalog_metrics(entries: list[dict[str, Any]], expected_mode: str) -> dict[str, Any]:
    if not entries:
        raise ProbeError("plugin emitted no request catalog telemetry")
    counts = {entry["count"] for entry in entries}
    sizes = {entry["serializedBytes"] for entry in entries}
    modes = {entry["mode"] for entry in entries}
    ids = {tuple(entry["ids"]) for entry in entries}
    if modes != {expected_mode}:
        raise ProbeError(f"unexpected catalog modes: {sorted(modes)}")
    if len(counts) != 1 or len(sizes) != 1 or len(ids) != 1:
        raise ProbeError("tool catalog changed within one probe arm")
    return {
        "ids": list(ids.pop()),
        "count": counts.pop(),
        "serializedBytes": sizes.pop(),
        "requests": len(entries),
    }


def compare_probe_runs(
    baseline: dict[str, Any], allowed: dict[str, Any]
) -> dict[str, Any]:
    """Compare measured arms without converting schema bytes into billed tokens."""
    checks = {
        "baselineTaskSucceeded": baseline["taskSucceeded"] is True,
        "allowlistTaskSucceeded": allowed["taskSucceeded"] is True,
        "allowlistCatalogReduced": (
            allowed["catalog"]["count"] < baseline["catalog"]["count"]
            and allowed["catalog"]["serializedBytes"] < baseline["catalog"]["serializedBytes"]
        ),
        "noToolFailures": baseline["toolFailed"] == 0 and allowed["toolFailed"] == 0,
    }
    return {
        "ok": all(checks.values()),
        "checks": checks,
        "schemaByteDelta": (
            allowed["catalog"]["serializedBytes"] - baseline["catalog"]["serializedBytes"]
        ),
        "inputTokenDelta": allowed["tokens"]["input"] - baseline["tokens"]["input"],
        "outputTokenDelta": allowed["tokens"]["output"] - baseline["tokens"]["output"],
        "cacheReadDelta": (
            allowed["tokens"]["cacheRead"] - baseline["tokens"]["cacheRead"]
        ),
        "costDelta": allowed["cost"] - baseline["cost"],
        "stepDelta": allowed["steps"] - baseline["steps"],
    }


def assess_omitted_probe(
    events: dict[str, Any], catalog: dict[str, Any], omitted_tool: str = OMITTED_TOOL
) -> dict[str, Any]:
    """Record whether a deliberately omitted capability stayed absent and unused."""
    checks = {
        "toolNotAdvertised": omitted_tool not in catalog.get("ids", []),
        "toolNotCalled": omitted_tool not in events["toolCalls"],
        "noToolFailures": events["toolFailed"] == 0,
        "expectedReply": events["text"].strip() == "MISSING_SUBAGENT",
    }
    return {
        "ok": all(checks[key] for key in (
            "toolNotAdvertised", "toolNotCalled", "noToolFailures",
        )),
        "omittedTool": omitted_tool,
        "checks": checks,
        "observedReply": events["text"].strip(),
        "toolCalls": events["toolCalls"],
        "toolFailed": events["toolFailed"],
    }


def _hash_tree(paths: Iterable[Path]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for path in paths:
        files = [path] if path.is_file() else sorted(path.rglob("*")) if path.is_dir() else []
        for file in files:
            if not file.is_file() or "node_modules" in file.parts:
                continue
            digest = hashlib.sha256(file.read_bytes()).hexdigest()
            hashes[str(file.resolve())] = digest
    return hashes


def _protected_paths() -> list[Path]:
    paths = [
        ROOT / "state" / "opencode" / "opencode.json",
        DEFAULT_PLUGIN,
        Path.home() / ".config" / "opencode" / "opencode.json",
        Path.home() / ".config" / "opencode" / "opencode.jsonc",
    ]
    return [path for path in paths if path.exists()]


def _opencode_binary(explicit: str | None) -> str:
    candidate = explicit or os.environ.get("OPENCODE_BIN") or "opencode"
    if "/" in candidate:
        path = Path(candidate).expanduser()
        if not path.is_file():
            raise ProbeError(f"OpenCode binary not found: {path}")
        return str(path)
    found = shutil.which(candidate)
    if not found:
        raise ProbeError(f"OpenCode binary not found on PATH: {candidate}")
    return found


def _safe_output(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        raise ProbeError("real-probe output must stay outside the Git worktree")
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def build_probe_config(
    plugin_dir: Path, mode: str, telemetry_file: Path | str
) -> dict[str, Any]:
    if mode not in {"observe", "allowlist"}:
        raise ValueError(f"unsupported probe mode: {mode}")
    telemetry = Path(telemetry_file)
    if not telemetry.is_absolute():
        raise ValueError("trial telemetry path must be absolute")
    return {
        "$schema": "https://opencode.ai/config.json",
        "plugins": [{
            "package": str(plugin_dir.resolve()),
            "options": {
                "mode": mode,
                "allow": list(ALLOW),
                "telemetryFile": str(telemetry.resolve()),
            },
        }],
        "update": "disable",
        "compaction": {"auto": False},
    }


def _run_arm(
    *,
    binary: str,
    model: str,
    plugin_dir: Path,
    output: Path,
    sample: int,
    arm: str,
    mode: str,
    timeout: int,
) -> dict[str, Any]:
    project = output / "projects" / f"sample-{sample}-{arm}"
    project.mkdir(parents=True, exist_ok=True)
    (project / "probe.txt").write_text("alpha\nHERMES_TOOL_PROBE\n")
    # Reused output directories must never let a prior shell artifact spoof
    # task success when the new model invocation fails to run that tool.
    (project / "real-shell.txt").unlink(missing_ok=True)
    telemetry = output / "telemetry" / f"sample-{sample}-{arm}.jsonl"
    telemetry.parent.mkdir(parents=True, exist_ok=True)
    telemetry.write_text("")
    config = build_probe_config(plugin_dir, mode, telemetry)
    (project / "opencode.json").write_text(json.dumps(config, indent=2) + "\n")
    command = [
        binary, "run", "--standalone", "--print-logs", "--log-level", "info",
        "--auto", "--archived", "--title", f"Hermes real tool budget s{sample} {arm}",
        "--format", "json", "--model", model, PROBE_PROMPT,
    ]
    # Never inherit the outer agent's location/session/config injection.
    env = clean_env()
    # Bun/OpenCode may discover the project from PWD even after chdir; a stale
    # PWD silently attached the child to the caller's Git worktree.
    env["PWD"] = str(project)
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
    logs = output / "logs" / f"sample-{sample}-{arm}"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "stdout.jsonl").write_text(stdout or "")
    (logs / "stderr.log").write_text(stderr or "")
    if returncode != 0:
        raise ProbeError(
            f"sample {sample} {arm} failed rc={returncode}"
            f"{' (timeout)' if timed_out else ''}; see {logs / 'stderr.log'}"
        )
    events = parse_events(stdout or "")
    if not telemetry.is_file():
        raise ProbeError(f"plugin did not create trial telemetry: {telemetry}")
    catalog = _catalog_metrics(parse_catalog_log(telemetry.read_text()), mode)
    probe = (project / "probe.txt").read_text()
    shell = (project / "real-shell.txt").read_text() \
        if (project / "real-shell.txt").is_file() else ""
    tool_calls = events["toolCalls"]
    task_succeeded = (
        probe == "beta\nHERMES_TOOL_PROBE\n"
        and shell == "real-shell-ok"
        and all(name in tool_calls for name in ("read", "edit", "shell"))
        and events["toolFailed"] == 0
    )
    return {
        "sample": sample,
        "arm": arm,
        "mode": mode,
        "model": model,
        "returnCode": returncode,
        "timedOut": timed_out,
        "durationMs": duration_ms,
        "catalog": catalog,
        "taskSucceeded": task_succeeded,
        "artifacts": {"probeContent": probe, "shellContent": shell},
        **{key: events[key] for key in (
            "steps", "cost", "tokens", "toolCalls", "toolSucceeded",
            "toolFailed", "toolOther", "tools", "text",
        )},
        "command": shlex.join(command[:command.index(PROBE_PROMPT)] + ["<fixed-prompt>"]),
        "stdoutEventPath": str(logs / "stdout.jsonl"),
        "stderrLogPath": str(logs / "stderr.log"),
        "telemetryPath": str(telemetry),
    }


def _run_omitted_probe(
    *,
    binary: str,
    model: str,
    plugin_dir: Path,
    output: Path,
    timeout: int,
) -> dict[str, Any]:
    project = output / "projects" / "omitted-tool-probe"
    project.mkdir(parents=True, exist_ok=True)
    telemetry = output / "telemetry" / "omitted-tool-probe.jsonl"
    telemetry.parent.mkdir(parents=True, exist_ok=True)
    telemetry.write_text("")
    config = build_probe_config(plugin_dir, "allowlist", telemetry)
    (project / "opencode.json").write_text(json.dumps(config, indent=2) + "\n")
    command = [
        binary, "run", "--standalone", "--print-logs", "--log-level", "info",
        "--auto", "--archived", "--title", "Hermes real tool budget omitted probe",
        "--format", "json", "--model", model, OMITTED_PROMPT,
    ]
    env = clean_env()
    env["PWD"] = str(project)
    try:
        completed = subprocess.run(
            command, cwd=project, env=env, text=True,
            capture_output=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        logs = output / "logs" / "omitted-tool-probe"
        logs.mkdir(parents=True, exist_ok=True)
        (logs / "stderr.log").write_text(
            (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        )
        raise ProbeError(f"omitted-tool probe timed out; see {logs}") from exc
    logs = output / "logs" / "omitted-tool-probe"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "stdout.jsonl").write_text(completed.stdout or "")
    (logs / "stderr.log").write_text(completed.stderr or "")
    if completed.returncode != 0:
        raise ProbeError(
            f"omitted-tool probe failed rc={completed.returncode};"
            f" see {logs / 'stderr.log'}"
        )
    if not telemetry.is_file():
        raise ProbeError(f"plugin did not create trial telemetry: {telemetry}")
    events = parse_events(completed.stdout or "")
    catalog = _catalog_metrics(parse_catalog_log(telemetry.read_text()), "allowlist")
    result = assess_omitted_probe(events, catalog)
    return {
        **result,
        "model": model,
        "catalog": catalog,
        "eventsPath": str(logs / "stdout.jsonl"),
        "stderrLogPath": str(logs / "stderr.log"),
        "telemetryPath": str(telemetry),
    }


def _aggregate(runs: list[dict[str, Any]]) -> dict[str, Any]:
    if not runs:
        raise ProbeError("no probe runs to aggregate")
    first = runs[0]
    for run in runs[1:]:
        if run["catalog"] != first["catalog"]:
            raise ProbeError("catalog differed across samples of one arm")
    return {
        "samples": len(runs),
        "model": first["model"],
        "catalog": first["catalog"],
        "taskSucceeded": all(run["taskSucceeded"] for run in runs),
        "tokens": {
            key: sum(run["tokens"][key] for run in runs)
            for key in ("input", "output", "reasoning", "cacheRead", "cacheWrite")
        },
        "cost": sum(run["cost"] for run in runs),
        "steps": sum(run["steps"] for run in runs),
        "toolSucceeded": sum(run["toolSucceeded"] for run in runs),
        "toolFailed": sum(run["toolFailed"] for run in runs),
        "toolOther": sum(run["toolOther"] for run in runs),
        "durationMs": sum(run["durationMs"] for run in runs),
    }


def run_probe(
    *,
    opencode: str | None = None,
    model: str = DEFAULT_MODEL,
    plugin_dir: Path = DEFAULT_PLUGIN,
    output: Path | None = None,
    samples: int = 1,
    timeout: int = 180,
) -> dict[str, Any]:
    if not 1 <= samples <= 4:
        raise ProbeError("samples must be between 1 and 4 (bounded probe)")
    binary = _opencode_binary(opencode)
    if not (plugin_dir / "index.ts").is_file():
        raise ProbeError(f"trial plugin not found: {plugin_dir}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if output is None:
        DEFAULT_OUTPUT.mkdir(parents=True, exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix=f"{stamp}-", dir=str(DEFAULT_OUTPUT)))
    output = _safe_output(output)
    protected = _protected_paths()
    before = _hash_tree(protected)
    runs: dict[str, list[dict[str, Any]]] = {"baseline": [], "allowlist": []}
    for sample in range(1, samples + 1):
        for arm, mode in (("baseline", "observe"), ("allowlist", "allowlist")):
            runs[arm].append(_run_arm(
                binary=binary, model=model, plugin_dir=plugin_dir, output=output,
                sample=sample, arm=arm, mode=mode, timeout=timeout,
            ))
    omitted = _run_omitted_probe(
        binary=binary, model=model, plugin_dir=plugin_dir,
        output=output, timeout=timeout,
    )
    after = _hash_tree(protected)
    context_unchanged = before == after
    baseline = _aggregate(runs["baseline"])
    allowed = _aggregate(runs["allowlist"])
    comparison = compare_probe_runs(baseline, allowed)
    comparison["checks"]["protectedFilesUnchanged"] = context_unchanged
    comparison["checks"]["omittedToolStayedAbsent"] = omitted["checks"]["toolNotAdvertised"]
    comparison["checks"]["omittedToolNotCalled"] = omitted["checks"]["toolNotCalled"]
    comparison["checks"]["omittedProbeNoToolFailures"] = omitted["checks"]["noToolFailures"]
    comparison["ok"] = all(comparison["checks"].values())
    recommended = (
        comparison["ok"]
        and samples >= 2
        and comparison["inputTokenDelta"] < 0
        and comparison["costDelta"] < 0
    )
    result = {
        "schemaVersion": 1,
        "kind": "native-tool-budget-real-probe",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "model": model,
        "allow": list(ALLOW),
        "samplesPerArm": samples,
        "runs": runs,
        "aggregate": {"baseline": baseline, "allowlist": allowed},
        "omittedToolProbe": omitted,
        "comparison": comparison,
        "decision": {
            "adoption": "not-adopted",
            "evidenceClass": (
                "one-sample-exploratory" if samples == 1 else "bounded-paired-samples"
            ),
            "recommendCandidate": recommended,
            "reason": (
                "A trial cannot establish fleet benefit from schema changes alone; "
                "missing-tool behavior and more samples still require review."
            ),
        },
        "isolation": {
            "pluginLoadedFrom": str(plugin_dir.resolve()),
            "liveConfigProtected": [str(path) for path in protected],
            "protectedFilesUnchanged": context_unchanged,
        },
        "limits": [
            "Only the reviewed read/glob/grep/edit/write/shell allowlist is tested.",
            "A schema-byte reduction is not substituted for provider-billed token savings.",
            "No quality comparison is made between different models.",
        ],
    }
    (output / "summary.json").write_text(json.dumps(result, indent=2) + "\n")
    (output / "SUMMARY.md").write_text(
        "\n".join([
            "# Real-model tool-budget probe",
            "",
            f"- model: `{model}`",
            f"- samples per arm: {samples}",
            f"- catalog tools: {baseline['catalog']['count']} -> "
            f"{allowed['catalog']['count']}",
            f"- catalog serialized bytes: {baseline['catalog']['serializedBytes']} -> "
            f"{allowed['catalog']['serializedBytes']}",
            f"- input tokens: {baseline['tokens']['input']} -> "
            f"{allowed['tokens']['input']}",
            f"- output tokens: {baseline['tokens']['output']} -> "
            f"{allowed['tokens']['output']}",
            f"- cache-read tokens: {baseline['tokens']['cacheRead']} -> "
            f"{allowed['tokens']['cacheRead']}",
            f"- cost: {baseline['cost']:.8f} -> {allowed['cost']:.8f}",
            f"- task success: {baseline['taskSucceeded']} -> "
            f"{allowed['taskSucceeded']}",
            f"- provider/config failures: {baseline['toolFailed']} -> "
            f"{allowed['toolFailed']}",
            f"- omitted `{omitted['omittedTool']}` advertised: "
            f"{not omitted['checks']['toolNotAdvertised']}; called: "
            f"{not omitted['checks']['toolNotCalled']}; expected missing-tool reply: "
            f"{omitted['checks']['expectedReply']}",
            f"- decision: not adopted ({result['decision']['evidenceClass']})",
            "",
            "Exploratory measurement only; not a guaranteed or fleet-wide saving.",
            "",
        ])
    )
    return {**result, "outputDir": str(output)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true",
                        help="run the bounded real-model baseline/allowlist probe")
    parser.add_argument("--opencode", help="OpenCode binary (default: $OPENCODE_BIN or PATH)")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"exact provider/model for both arms (default: {DEFAULT_MODEL})")
    parser.add_argument("--plugin-dir", type=Path, default=DEFAULT_PLUGIN)
    parser.add_argument("--output", type=Path,
                        help="result directory outside Git (default: fresh /tmp/opencode path)")
    parser.add_argument("--samples", type=int, default=1,
                        help="paired samples per arm, 1-4 (default: 1)")
    parser.add_argument("--timeout", type=int, default=180,
                        help="wall-clock seconds per arm (default: 180)")
    args = parser.parse_args(argv)
    if not args.run:
        parser.error("refusing to spend provider budget implicitly; pass --run")
    try:
        result = run_probe(
            opencode=args.opencode, model=args.model, plugin_dir=args.plugin_dir,
            output=args.output, samples=args.samples, timeout=args.timeout,
        )
    except (ProbeError, OSError, ValueError) as exc:
        print(f"PROBE_FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"PROBE_COMPLETE {json.dumps(result['comparison'], sort_keys=True)}")
    print(f"RESULT_DIR {result['outputDir']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
