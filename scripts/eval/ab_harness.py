#!/usr/bin/env python3
"""Reproducible A/B harness: OpenCode vs pi on versioned fixture tasks.

Each task is a self-contained repository fixture (files + hidden acceptance
tests). Both legs get the same initial commit, prompt, explicit model/tier and
local router endpoint; hidden tests are written only after the agent exits, so
the pass/fail signal is objective. Runs are sequential and alternate A/B/B/A
order to reduce time/order bias.

Usage:
  ab_harness.py --tasks state/eval/ab_tasks.json \
      --model tier/manager-min --repeat 1 --timeout 300 \
      --out reports/ab.json --markdown reports/ab.md

The default leg binaries are ``opencode`` and ``pi``; pass absolute paths or
fake executables in tests. For pi, a Node >= 20.6 bin dir is prepended to PATH.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

OPENCODE_DEFAULT = os.environ.get("HERMES_OPENCODE_BIN", "") or "opencode"
PI_DEFAULT = os.environ.get("HERMES_PI_BIN", "") or "pi"
DEFAULT_NODE = os.environ.get("HERMES_PI_NODE", "")


def _find_node() -> str | None:
    home = Path.home()
    cands = [Path(DEFAULT_NODE)] if DEFAULT_NODE else []
    cands += [
        home / ".local" / "node22" / "bin" / "node",
        home / ".local" / "opt" / "node-v22.17.0-linux-x64" / "bin" / "node",
        home / ".local" / "node" / "node-v22.11.0-linux-x64" / "bin" / "node",
        Path("/usr/local/bin/node"),
        Path("/usr/bin/node"),
    ]
    for c in cands:
        if not c.exists():
            continue
        try:
            out = subprocess.run([str(c), "--version"], capture_output=True, text=True, timeout=5)
            m = re.match(r"v?(\d+)", out.stdout.strip())
            if m and int(m.group(1)) >= 20:
                return str(c)
        except Exception:
            pass
    found = shutil.which("node")
    return found


def build_opencode_cmd(binary: str, model: str, prompt: str) -> list[str]:
    model_arg = model if "/" in model and model.startswith("zaiproxy/") else f"zaiproxy/{model}"
    return [binary, "run", "--model", model_arg, "--agent", "fleet-worker",
            "--format", "json", "--", prompt]


def build_pi_cmd(binary: str, model: str, prompt: str) -> list[str]:
    return [binary, "--print", "--mode", "json", "--provider", "flat-router",
            "--model", model, "--no-session", "--no-extensions", "--no-skills",
            "--no-context-files", prompt]


def _json_objects(text: str):
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                yield obj
        except Exception:
            # Some CLIs pretty-print a single object or mix text; try whole text once later.
            continue


def extract_usage(text: str) -> dict:
    """Sum token/cost fields from OpenCode/pi JSON event output.

    pi puts a ``usage`` object on assistant messages (input/output/cacheRead/
    cacheWrite/cost). OpenCode's ``step_finish`` event carries a ``tokens``
    object (input/output/reasoning/cache.read/cache.write) plus optional cost.
    Only those two containers are interpreted, so nested duplicate/metadata
    numbers are not double-counted.
    """
    totals = {"input_tokens": 0, "output_tokens": 0, "cache_tokens": 0, "cost_usd": 0.0}

    def add_container(d):
        if not isinstance(d, dict):
            return
        low = {str(k).lower(): v for k, v in d.items()}
        for name, val in low.items():
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                continue
            if name in ("input", "input_tokens", "inputtokens", "prompt_tokens", "prompttokens"):
                totals["input_tokens"] += int(val)
            elif name in ("output", "output_tokens", "outputtokens", "completion_tokens", "completiontokens"):
                totals["output_tokens"] += int(val)
            elif name in ("cacheread", "cache_read", "cache_read_input_tokens", "cache_read_tokens", "cachereadinputtokens"):
                totals["cache_tokens"] += int(val)
            elif name in ("cost", "cost_usd", "costusd", "total_cost"):
                totals["cost_usd"] += float(val)
        cache = low.get("cache")
        if isinstance(cache, dict):
            cl = {str(k).lower(): v for k, v in cache.items()}
            for name in ("read", "cache_read", "cacheread"):
                if isinstance(cl.get(name), (int, float)):
                    totals["cache_tokens"] += int(cl[name])
                    break
        cost = low.get("cost")
        if isinstance(cost, dict):
            for name in ("total", "cost", "usd"):
                if isinstance(cost.get(name), (int, float)):
                    totals["cost_usd"] += float(cost[name])
                    break

    def walk(obj):
        if isinstance(obj, dict):
            has_container = any(str(k).lower() in ("usage", "tokens")
                                and isinstance(v, dict) for k, v in obj.items())
            if has_container:
                c = obj.get("cost")
                if isinstance(c, (int, float)) and not isinstance(c, bool):
                    totals["cost_usd"] += float(c)
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in ("usage", "tokens") and isinstance(v, dict):
                    add_container(v)
                    continue  # do not recurse into the counted container
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(obj, list):
            for v in obj:
                if isinstance(v, (dict, list)):
                    walk(v)

    objs = list(_json_objects(text))
    if not objs:
        try:
            whole = json.loads(text)
            walk(whole)
        except Exception:
            pass
    else:
        for o in objs:
            walk(o)
    return totals


def _make_repo(workdir: Path, files: dict) -> None:
    workdir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = workdir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=workdir, check=False)
    subprocess.run(["git", "config", "user.email", "operator@example.com"], cwd=workdir, check=False)
    subprocess.run(["git", "config", "user.name", "AB Harness"], cwd=workdir, check=False)
    subprocess.run(["git", "add", "-A"], cwd=workdir, check=False)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=workdir, check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_leg(leg: str, workdir: Path, prompt: str, model: str, timeout: int,
            binary: str, node: str | None, env_extra: dict | None = None) -> dict:
    if leg == "opencode":
        cmd = build_opencode_cmd(binary, model, prompt)
    elif leg == "pi":
        cmd = build_pi_cmd(binary, model, prompt)
    else:
        raise ValueError(leg)
    env = dict(os.environ)
    if leg == "pi" and node:
        env["PATH"] = f"{Path(node).parent}:{env.get('PATH', '')}"
    if env_extra:
        env.update(env_extra)
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=str(workdir), capture_output=True, text=True,
                              timeout=timeout, env=env)
        rc, out, err, timed_out = proc.returncode, proc.stdout, proc.stderr, False
    except subprocess.TimeoutExpired as exc:
        rc, timed_out = 124, True
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = (exc.stderr if isinstance(exc.stderr, str) else "") + f"\ntimed out after {timeout}s"
    elapsed = round(time.time() - t0, 3)
    return {"leg": leg, "cmd": cmd, "wall_s": elapsed, "exit_code": rc,
            "timed_out": timed_out, "stdout": out, "stderr": err,
            "usage": extract_usage(out + "\n" + err)}


def grade(workdir: Path, task: dict) -> tuple[bool, str]:
    for rel, content in (task.get("hidden_files") or {}).items():
        p = workdir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    cmd = task.get("test_cmd")
    if not cmd:
        return False, "no test_cmd"
    proc = subprocess.run(cmd, shell=True, cwd=str(workdir), capture_output=True,
                          text=True, timeout=120)
    return proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]


def summarise(results: list[dict], legs: list[str]) -> dict:
    out = {}
    for leg in legs:
        rows = [r for r in results if r["leg"] == leg]
        passed = [r for r in rows if r["passed"]]
        costs = [r["usage"].get("cost_usd", 0.0) for r in rows]
        in_tok = [r["usage"].get("input_tokens", 0) for r in rows]
        out_tok = [r["usage"].get("output_tokens", 0) for r in rows]
        walls = [r["wall_s"] for r in rows]
        def med(xs):
            return round(statistics.median(xs), 4) if xs else 0
        out[leg] = {
            "runs": len(rows),
            "passed": len(passed),
            "pass_rate": round(len(passed) / len(rows), 4) if rows else 0.0,
            "median_wall_s": med(walls),
            "median_cost_usd": med(costs),
            "median_input_tokens": med(in_tok),
            "median_output_tokens": med(out_tok),
        }
    return out


def decide(summary: dict, default_leg: str = "opencode") -> dict:
    """Pre-registered rule: pass rate first; then adopt challenger only if
    it cuts median cost or wall time by >=20% without losing pass rate."""
    legs = list(summary)
    if len(legs) < 2:
        return {"winner": default_leg or (legs[0] if legs else None), "reason": "single leg"}
    a = summary.get("opencode")
    b = summary.get("pi")
    if not a or not b:
        return {"winner": default_leg, "reason": "missing leg"}
    if a["pass_rate"] != b["pass_rate"]:
        w = "opencode" if a["pass_rate"] > b["pass_rate"] else "pi"
        return {"winner": w, "reason": "pass_rate"}
    # equal pass rate: challenger pi must improve cost or wall by >=20%
    def improves(base, alt):
        if base <= 0:
            return alt < base
        return alt <= base * 0.8
    if improves(a["median_cost_usd"], b["median_cost_usd"]):
        return {"winner": "pi", "reason": "cost_improvement_ge_20pct"}
    if improves(a["median_wall_s"], b["median_wall_s"]):
        return {"winner": "pi", "reason": "wall_improvement_ge_20pct"}
    return {"winner": "opencode", "reason": "default_tie_or_no_clear_pi_gain"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tasks", required=True, type=Path)
    ap.add_argument("--legs", default="opencode,pi")
    ap.add_argument("--model", default="tier/manager-min")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--work-root", type=Path, default=Path.home() / "worktrees" / "ab")
    ap.add_argument("--out", type=Path, default=Path.home() / "reports" / "ab-results.json")
    ap.add_argument("--markdown", type=Path, default=None)
    ap.add_argument("--opencode-bin", default=OPENCODE_DEFAULT)
    ap.add_argument("--pi-bin", default=PI_DEFAULT)
    ap.add_argument("--keep", action="store_true")
    args = ap.parse_args(argv)

    spec = json.loads(args.tasks.read_text(encoding="utf-8"))
    tasks = spec.get("tasks", []) if isinstance(spec, dict) else spec
    legs = [x.strip() for x in args.legs.split(",") if x.strip()]
    if any(l not in ("opencode", "pi") for l in legs):
        ap.error("legs must be opencode and/or pi")
    node = _find_node() if "pi" in legs else None
    if "pi" in legs and not node:
        print("ab_harness: Node >=20.6 not found for pi", file=sys.stderr)
        return 127
    run_id = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    root = args.work_root / run_id
    results = []
    for ti, task in enumerate(tasks):
        for rep in range(args.repeat):
            order = list(legs)
            if len(order) > 1 and (ti + rep) % 2 == 1:
                order.reverse()
            for leg in order:
                wd = root / task["id"] / f"r{rep}" / leg
                _make_repo(wd, task.get("files") or {})
                bin_path = args.opencode_bin if leg == "opencode" else args.pi_bin
                r = run_leg(leg, wd, task["prompt"], args.model, args.timeout,
                            bin_path, node)
                try:
                    passed, grade_out = grade(wd, task)
                except subprocess.TimeoutExpired:
                    passed, grade_out = False, "grading timed out"
                r.update({"task": task["id"], "repeat": rep, "passed": passed,
                          "grade_output": grade_out, "workdir": str(wd)})
                results.append(r)
                print(f"[{task['id']} r{rep}] {leg}: {'PASS' if passed else 'FAIL'} "
                      f"rc={r['exit_code']} wall={r['wall_s']}s")
                if not args.keep and wd.exists():
                    shutil.rmtree(wd, ignore_errors=True)
    summary = summarise(results, legs)
    decision = decide(summary) if len(legs) > 1 else {"winner": legs[0], "reason": "single leg"}
    report = {"run_id": run_id, "model": args.model, "repeat": args.repeat,
              "timeout_s": args.timeout, "tasks": [t["id"] for t in tasks],
              "summary": summary, "decision": decision,
              "runs": [{k: v for k, v in r.items() if k not in ("stdout", "stderr")} | {
                  "stdout_tail": r["stdout"][-1000:], "stderr_tail": r["stderr"][-1000:]}
                  for r in results]}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    md = [f"# A/B harness report — {run_id}", "",
          f"Model: `{args.model}` · repeats: {args.repeat} · timeout: {args.timeout}s",
          f"Decision: **{decision['winner']}** ({decision['reason']})", "",
          "| leg | runs | passed | pass_rate | median wall s | median cost usd | median in tok | median out tok |",
          "|---|---|---|---|---|---|---|---|"]
    for leg, s in summary.items():
        md.append(f"| {leg} | {s['runs']} | {s['passed']} | {s['pass_rate']} | "
                  f"{s['median_wall_s']} | {s['median_cost_usd']} | "
                  f"{s['median_input_tokens']} | {s['median_output_tokens']} |")
    md += ["", "| task | repeat | leg | result | rc | wall s | cost usd |",
           "|---|---|---|---|---|---|---|"]
    for r in results:
        md.append(f"| {r['task']} | {r['repeat']} | {r['leg']} | "
                  f"{'PASS' if r['passed'] else 'FAIL'} | {r['exit_code']} | "
                  f"{r['wall_s']} | {r['usage'].get('cost_usd', 0.0)} |")
    md_text = "\n".join(md) + "\n"
    md_path = args.markdown or args.out.with_suffix(".md")
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(md_text, encoding="utf-8")
    print(f"ab_harness: wrote {args.out} and {md_path}; decision={decision}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
