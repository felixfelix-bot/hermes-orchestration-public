#!/usr/bin/env python3
"""router_auto_guard — detect stale/missing Fleet auto router code.

Checks that the live router files match the canonical repo and that the live
proxy still contains the auto-profile hooks (the 2026-12-16 live drift ran a
pre-auto_triage proxy and returned 503 no_candidate_lane for tier/auto).

Optional --smoke-url sends a tiny /v1/chat/completions request with
model=tier/auto and requires HTTP 200 plus the auto triage response headers.
--key-file is optional (loopback on the router grants auth); pass it when
smoking through a token-authenticated front. --alert posts failures to the
operator-alert channel via operator_alert.post_alert with cooldown.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve()
_HOME_REPO = pathlib.Path.home() / "repos" / "hermes-orchestration"
REPO_DEFAULT = _HOME_REPO if _HOME_REPO.is_dir() else HERE.parents[2]
BOT_DEFAULT = pathlib.Path.home() / ".hermes" / "bot"

# repo-relative -> live-relative
FILES = {
    "scripts/engine/zai_proxy.py": "zai_proxy.py",
    "scripts/engine/flat_router.py": "flat_router.py",
    "scripts/engine/src/auto_triage.py": "src/auto_triage.py",
    "scripts/engine/src/context_profiles.py": "src/context_profiles.py",
    "scripts/engine/src/model_ranking.py": "src/model_ranking.py",
    "state/fleet/model_tiers.yaml": "model_tiers.yaml",
    "state/fleet/model_benchmarks.yaml": "model_benchmarks.yaml",
    "state/fleet/model_context.yaml": "model_context.yaml",
    "state/fleet/quality_bands.yaml": "quality_bands.yaml",
    "config/desired/router/model_context_registry.json": "model_context_registry.json",
}

MARKERS = {
    "scripts/engine/zai_proxy.py": ("_AUTO_TIER_PROFILES", "tier/auto-1m", "_auto_triage_request"),
    "scripts/engine/src/auto_triage.py": ("context_profile", "context_profiles"),
    "scripts/engine/src/context_profiles.py": ("tier/auto-1m", "effective_context"),
    "scripts/engine/src/model_ranking.py": ("select_candidate", "bang_for_buck",
                                            "apply_snapshot_dominance"),
}


def sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def check_files(repo: pathlib.Path, bot: pathlib.Path) -> list[str]:
    errors: list[str] = []
    for rel, live_rel in FILES.items():
        src, dst = repo / rel, bot / live_rel
        if not src.is_file():
            errors.append(f"repo missing: {rel}")
            continue
        if not dst.is_file():
            errors.append(f"live missing: {dst}")
            continue
        if sha256(src) != sha256(dst):
            errors.append(f"hash drift: {rel} != {dst}")
    for rel, needles in MARKERS.items():
        dst = bot / FILES[rel]
        try:
            text = dst.read_text(errors="ignore")
        except Exception:
            continue
        for needle in needles:
            if needle not in text:
                errors.append(f"live {dst} lacks marker {needle!r}")
    return errors


def _alert(errors: list[str], topic: str, cooldown: float) -> str:
    """Post a concise operator alert; never raise. Returns alert result."""
    try:
        mod = None
        try:
            import operator_alert as mod  # type: ignore
        except Exception:
            p = pathlib.Path(__file__).resolve().with_name("operator_alert.py")
            spec = importlib.util.spec_from_file_location("operator_alert", p)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
        if mod is None:
            return "unconfigured"
        msg = "Fleet auto guard failed on " + str(pathlib.Path.home()) + ": " + "; ".join(errors[:6])
        return str(mod.post_alert(msg, topic=topic, cooldown_s=cooldown,
                                  tag="t=fleet-alert"))
    except Exception as exc:
        print(f"WARN alert failed: {exc}", file=sys.stderr)
        return "failed"


def _remediate(repo: pathlib.Path, script: str, limit: str, cooldown: float,
               now: float | None = None, state_path: pathlib.Path | None = None) -> str:
    """Enqueue a safe converge from canonical repo; bounded by cooldown."""
    try:
        now = now if now is not None else time.time()
        state_path = state_path or (pathlib.Path.home() / ".hermes" / "bot" / ".fleet_auto_guard_remediate.json")
        try:
            last = float(json.loads(state_path.read_text()).get("last", 0) or 0)
        except Exception:
            last = 0.0
        if cooldown > 0 and now - last < cooldown:
            return "cooldown"
        sp = pathlib.Path(script).expanduser()
        if not sp.is_file():
            return "unavailable"
        env = dict(os.environ)
        env["HERMES_ORCH_REPO"] = str(repo)
        # converge_request only queues; the single-owner drain timer applies.
        r = subprocess.run([str(sp), "playbook-live-router.yml", "--limit", limit],
                           cwd=str(repo), env=env, capture_output=True, text=True,
                           timeout=30)
        if r.returncode == 0:
            try:
                state_path.parent.mkdir(parents=True, exist_ok=True)
                state_path.write_text(json.dumps({"last": now, "ts": now}))
            except Exception:
                pass
            return "queued"
        return f"failed rc={r.returncode}"
    except Exception as exc:
        return f"failed {exc}"


def smoke(url: str, key_file: str = "", timeout: float = 30.0) -> list[str]:
    errors: list[str] = []
    try:
        headers = {"Content-Type": "application/json"}
        if key_file:
            key = pathlib.Path(key_file).read_text().strip()
            headers["Authorization"] = f"Bearer {key}"
        payload = json.dumps({
            "model": "tier/auto",
            "messages": [{"role": "user", "content": "Reply OK only."}],
            "max_tokens": 8,
            "stream": False,
        }).encode()
        req = urllib.request.Request(url, data=payload, method="POST",
                                     headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            if resp.status != 200:
                errors.append(f"smoke status {resp.status}")
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            if "x-hermes-triage-tier" not in hdrs:
                errors.append("smoke response missing X-Hermes-Triage-Tier")
            if "no lane declares" in body:
                errors.append("smoke body contains no lane declares")
    except Exception as exc:
        errors.append(f"smoke failed: {exc}")
    return errors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo-dir", default=str(REPO_DEFAULT))
    ap.add_argument("--bot-dir", default=str(BOT_DEFAULT))
    ap.add_argument("--smoke-url", default="")
    ap.add_argument("--key-file", default="")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--alert", action="store_true",
                    help="post failures via operator_alert with cooldown")
    ap.add_argument("--alert-topic", default="fleet-auto-guard")
    ap.add_argument("--alert-cooldown", type=float, default=3600.0)
    ap.add_argument("--remediate", action="store_true",
                    help="queue a bounded converge from the canonical repo on failure")
    ap.add_argument("--remediate-script",
                    default=str(pathlib.Path.home() / ".hermes" / "scripts" / "converge_request.sh"))
    ap.add_argument("--remediate-limit", default="node-f")
    ap.add_argument("--remediate-cooldown", type=float, default=600.0)
    args = ap.parse_args(argv)
    errors = check_files(pathlib.Path(args.repo_dir), pathlib.Path(args.bot_dir))
    if args.smoke_url:
        errors += smoke(args.smoke_url, args.key_file, args.timeout)
    if errors:
        for e in errors:
            print(f"FAIL {e}", file=sys.stderr)
        if args.remediate:
            rres = _remediate(pathlib.Path(args.repo_dir), args.remediate_script,
                              args.remediate_limit, args.remediate_cooldown)
            print(f"remediate: {rres}", file=sys.stderr)
        if args.alert:
            res = _alert(errors, args.alert_topic, args.alert_cooldown)
            print(f"operator_alert: {res} (topic={args.alert_topic})", file=sys.stderr)
        return 1
    print("OK router auto files match repo and required hooks are present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
