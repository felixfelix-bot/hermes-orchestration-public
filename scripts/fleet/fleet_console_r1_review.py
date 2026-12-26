#!/usr/bin/env python3
"""Run the R1 cold cross-family review of PR #792 for kanban t_4744576c.

Design (per the llm-lane-failover skill):
  - GATE FIRST: probe for a CAPABLE lane, not just a live one. A lane that
    answers 200 but is downgraded to a different model (or returns empty
    content) is a FAILED lane, not a verdict.
  - If no capable lane: exit 0 SILENTLY. Empty stdout = no delivery, no nagging.
    The kanban card stays put; a retry cron re-runs this later.
  - If a capable lane answers: run the review, write the artifact to
    ~/reports/reviews/, attach it to the card, and print the delivery.

Never downgrades. Never fabricates a verdict.
"""
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone

PROXY = "http://localhost:9099/v1/chat/completions"
ENV_PATH = "/home/fleet/.hermes/profiles/manager/.env"
PROMPT_PATH = "/home/fleet/.hermes/profiles/manager/scripts/fleet_console_r1_prompt.md"
OUT_DIR = "/home/fleet/reports/reviews"
CARD = "t_4744576c"
BOARD = "fleet-console"
PR_URL = "https://github.com/example-user/hermes-orchestration/pull/792"
PR_HEAD = "pr/fleet-relay-role"

# Candidate lanes: author family is deepseek, so a glm/kimi/qwen lane is a
# genuine cross-family reviewer. Several are tried; only a capable one is used.
LANES = ["glm-5.3", "glm-5.2", "tier/review-glm", "kimi-k2.7-code", "glm-4.6"]
# Models that mean "the router downgraded me" — treat as FAILED, not a verdict.
DOWNGRADES = {"deepseek-flash", "deepseek/deepseek-v4-flash",
              "deepseek/deepseek-v4.1-flash", "glm-4.5-flash"}


def api_key() -> str:
    txt = open(ENV_PATH).read()
    for key in ("GLM_API_KEY=", "ZAI_API_KEY="):
        if key in txt:
            return txt.split(key)[1].splitlines()[0].strip()
    raise SystemExit("no api key found")


def probe(lane: str, key: str, probe_chars: int = 30000):
    """Return (ok, served_model, content). ok=False if dead OR downgraded/empty."""
    body = json.dumps({
        "model": lane,
        "messages": [{"role": "user",
                      "content": "x" * probe_chars + "\nReply with exactly: PROBE-OK"}],
        "max_tokens": 12, "temperature": 0,
    }).encode()
    req = urllib.request.Request(PROXY, data=body, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json",
        # Family-invariant review: served or fail closed, never cross-family.
        "X-No-Class-Fallback": "1", "X-Task-Type": "review"})
    try:
        d = json.load(urllib.request.urlopen(req, timeout=120))
    except Exception:
        return False, None, None
    served = d.get("model")
    content = (d["choices"][0]["message"].get("content") or "").strip()
    if served in DOWNGRADES or not content:
        return False, served, content
    return True, served, content


def run_review(lane: str, key: str):
    prompt = open(PROMPT_PATH).read()
    body = json.dumps({
        "model": lane,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 4000, "temperature": 0,
    }).encode()
    req = urllib.request.Request(PROXY, data=body, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json",
        # Family-invariant review: served or fail closed, never cross-family.
        "X-No-Class-Fallback": "1", "X-Task-Type": "review"})
    d = json.load(urllib.request.urlopen(req, timeout=280))
    served = d.get("model")
    msg = d["choices"][0]["message"]
    content = (msg.get("content") or "").strip()
    if served in DOWNGRADES or not content:
        return None, served
    return content, served


def main():
    key = api_key()

    # --- capability gate: find a genuinely capable cross-family lane ---
    chosen = None
    for lane in LANES:
        ok, served, _ = probe(lane, key)
        if ok:
            chosen = lane
            print(f"[gate] capable lane: {lane} (served {served})", file=sys.stderr)
            break
        print(f"[gate] lane {lane} NOT capable (served={served})", file=sys.stderr)

    if not chosen:
        # Silent: no capable lane. Do not deliver, do not downgrade.
        print("[gate] no capable lane — queueing, silent exit", file=sys.stderr)
        return 0

    verdict, served = run_review(chosen, key)
    if not verdict:
        print(f"[review] lane {chosen} degraded mid-run (served={served})", file=sys.stderr)
        return 0

    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    path = os.path.join(OUT_DIR, f"fleet-console-{CARD}-{served or chosen}.md".replace("/", "_"))
    header = (f"# Cold cross-family review — PR #792 (kanban {CARD})\n\n"
              f"- reviewer_model: `{served or chosen}` (requested `{chosen}`)\n"
              f"- author family: deepseek (worker-fips) — cross-family: YES\n"
              f"- PR: {PR_URL} (head branch `{PR_HEAD}`)\n"
              f"- reviewed_at: {stamp}\n\n---\n\n")
    open(path, "w").write(header + verdict)

    # attach to the card + comment
    env = {**os.environ, "HERMES_URGENCY_EXEMPT": "1"}
    subprocess.run(["hermes", "kanban", "--board", BOARD, "attach", CARD, path],
                   capture_output=True, text=True, env=env)
    first = verdict.strip().splitlines()[0][:120] if verdict.strip() else "(no verdict line)"
    subprocess.run(["hermes", "kanban", "--board", BOARD, "comment", CARD,
                    f"R1 COLD CROSS-FAMILY REVIEW COMPLETE\n\n"
                    f"reviewer_model: {served or chosen}\nauthor family: deepseek — cross-family: YES\n"
                    f"VERDICT LINE: {first}\nFULL_REVIEW: {path}"],
                   capture_output=True, text=True, env=env)

    # DELIVERY (non-empty stdout)
    print(f"R1 cold cross-family review of PR #792 complete — verdict: {first}")
    print(f"reviewer_model: {served or chosen} (cross-family vs deepseek author)")
    print(f"artifact: {path}")
    print(f"PR: {PR_URL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
