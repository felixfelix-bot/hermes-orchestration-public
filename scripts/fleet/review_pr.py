#!/usr/bin/env python3
"""Cold cross-family PR review — capability-gated, never downgraded.

Usage:
  review_pr.py --card t_8e71905d --pr 811 --head pr/fleet-agent \
               --prompt /path/to/prompt.md [--board fleet-console] [--author-family deepseek]

Design (per the llm-lane-failover skill):
  - GATE FIRST: probe for a CAPABLE lane, not just a live one. A lane that
    answers 200 but is served by a substituted model (or returns empty content)
    is a FAILED lane, not a verdict.
  - If no capable lane: exit 0 SILENTLY. Empty stdout = no delivery, no nagging.
    The kanban card stays put and the retry cron re-runs this later.
  - If a capable lane answers: write the artifact to ~/reports/reviews/, attach
    it to the card, comment, and print a delivery line.

Never downgrades. Never fabricates a verdict.

Cross-family rule: the served model's family must DIFFER from the author family,
or the review satisfies no gate. Family is inferred from the model id.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone

PROXY = "http://localhost:9099/v1/chat/completions"
ENV_PATH = "/home/fleet/.hermes/profiles/manager/.env"
OUT_DIR = "/home/fleet/reports/reviews"
DEFAULT_BOARD = "fleet-console"

# Candidate lanes, cheapest-first. Several are tried; only a capable one is used.
# Order matters: put lanes that ACTUALLY serve their own family first. Measured
# 2026-10-14: every glm/kimi/qwen alias is silently substituted to a deepseek
# lane by the router, so those can NEVER satisfy a cross-family gate against a
# deepseek author. The openai lanes serve genuinely.
LANES = ["gpt-5.6-terra", "gpt-6-astra", "gpt-5.5",
         "tier/review-openai", "gpt-5.6",
         # these are kept as fallbacks for when the author family is NOT deepseek
         "glm-5.3", "kimi-k3", "tier/review-qwen", "minimax-m3"]

# Served-model ids that mean "the router downgraded me" — FAILED, not a verdict.
DOWNGRADES = {"deepseek-flash", "deepseek/deepseek-v4-flash",
              "deepseek/deepseek-v4.1-flash", "deepseek-v4.1-flash",
              "deepseek-ai/DeepSeek-V4.1-Flash", "deepseek-ai/DeepSeek-V4-Pro",
              "glm-4.5-flash"}


def family_of(model: str) -> str:
    """Infer the model family from an id. Unknown -> its own family (never
    accidentally equal to the author's)."""
    m = (model or "").lower()
    if "deepseek" in m:
        return "deepseek"
    if "glm" in m or "zai" in m or "z.ai" in m:
        return "glm"
    if "kimi" in m or "moonshot" in m:
        return "kimi"
    if "qwen" in m:
        return "qwen"
    if m.startswith("gpt") or "openai" in m or "astra" in m:
        return "openai"
    if "minimax" in m:
        return "minimax"
    return m or "unknown"


def api_key() -> str:
    txt = open(ENV_PATH).read()
    for key in ("GLM_API_KEY=", "ZAI_API_KEY="):
        if key in txt:
            return txt.split(key)[1].splitlines()[0].strip()
    raise SystemExit("no api key found")


def _post(body: dict, key: str, timeout: int):
    req = urllib.request.Request(
        PROXY, data=json.dumps(body).encode(),
        # X-No-Class-Fallback: a review must be served by the requested family or
        # fail; never by a silently-substituted sibling (cross-family gate).
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                 "X-No-Class-Fallback": "1"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def probe(lane: str, key: str, author_family: str, probe_chars: int = 30000):
    """(ok, served_model, reason). ok=False if dead, downgraded, empty, or
    same-family as the author (which would satisfy no cross-family gate)."""
    try:
        d = _post({"model": lane,
                   "messages": [{"role": "user",
                                 "content": "x" * probe_chars + "\nReply with exactly: PROBE-OK"}],
                   "max_tokens": 12, "temperature": 0}, key, 120)
    except Exception as e:
        return False, None, f"dead ({type(e).__name__})"
    served = d.get("model")
    content = ((d.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()
    if served in DOWNGRADES:
        return False, served, "downgraded"
    if not content:
        return False, served, "empty content"
    if family_of(served) == author_family:
        return False, served, f"same family as author ({author_family})"
    return True, served, "capable"


def run_review(lane: str, key: str, prompt: str, author_family: str):
    """(content, served) or (None, served) if degraded mid-run."""
    try:
        d = _post({"model": lane,
                   "messages": [{"role": "user", "content": prompt}],
                   "max_tokens": 6000, "temperature": 0}, key, 280)
    except Exception as e:
        print(f"[review] lane {lane} failed: {type(e).__name__}", file=sys.stderr)
        return None, None
    served = d.get("model")
    msg = (d.get("choices") or [{}])[0].get("message", {})
    content = (msg.get("content") or "").strip()
    if served in DOWNGRADES or not content or family_of(served) == author_family:
        return None, served
    return content, served


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--card", required=True, help="kanban task id")
    ap.add_argument("--pr", required=True, help="PR number")
    ap.add_argument("--head", required=True, help="PR head branch")
    ap.add_argument("--prompt", required=True, help="path to the review prompt")
    ap.add_argument("--board", default=DEFAULT_BOARD)
    ap.add_argument("--author-family", default="deepseek")
    ap.add_argument("--repo", default="example-user/hermes-orchestration")
    a = ap.parse_args()

    pr_url = f"https://github.com/{a.repo}/pull/{a.pr}"
    key = api_key()

    chosen, served = None, None
    for lane in LANES:
        ok, s, why = probe(lane, key, a.author_family)
        print(f"[gate] {lane}: {why}" + (f" (served {s})" if s else ""), file=sys.stderr)
        if ok:
            chosen, served = lane, s
            break

    if not chosen:
        print("[gate] no capable cross-family lane — queueing, silent exit", file=sys.stderr)
        return 0   # silent: empty stdout = no delivery

    prompt = open(a.prompt).read()
    verdict, served = run_review(chosen, key, prompt, a.author_family)
    if not verdict:
        print(f"[review] lane {chosen} degraded mid-run (served={served})", file=sys.stderr)
        return 0

    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
    safe = (served or chosen).replace("/", "_")
    path = os.path.join(OUT_DIR, f"{a.board}-{a.card}-{safe}.md")
    header = (f"# Cold cross-family review — PR #{a.pr} (kanban {a.card})\n\n"
              f"- reviewer_model: `{served or chosen}` (requested `{chosen}`)\n"
              f"- author family: {a.author_family} — cross-family: YES\n"
              f"- PR: {pr_url} (head branch `{a.head}`)\n"
              f"- reviewed_at: {stamp}\n\n---\n\n")
    open(path, "w").write(header + verdict)

    env = {**os.environ, "HERMES_URGENCY_EXEMPT": "1"}
    subprocess.run(["hermes", "kanban", "--board", a.board, "attach", a.card, path],
                   capture_output=True, text=True, env=env)
    first = verdict.strip().splitlines()[0][:120] if verdict.strip() else "(no verdict line)"
    subprocess.run(["hermes", "kanban", "--board", a.board, "comment", a.card,
                    f"COLD CROSS-FAMILY REVIEW COMPLETE (PR #{a.pr})\n\n"
                    f"reviewer_model: {served or chosen}\n"
                    f"author family: {a.author_family} — cross-family: YES\n"
                    f"VERDICT LINE: {first}\nFULL_REVIEW: {path}"],
                   capture_output=True, text=True, env=env)

    print(f"cold cross-family review of PR #{a.pr} complete — verdict: {first}")
    print(f"reviewer_model: {served or chosen} (cross-family vs {a.author_family} author)")
    print(f"artifact: {path}")
    print(f"PR: {pr_url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
