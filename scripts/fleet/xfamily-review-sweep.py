#!/usr/bin/env python3
"""Cross-family review sweep -- one-shot router calls (no agent children).

Why one-shot: `delegate_task` children inherit `delegation.model` (glm-5.2 =
zhipu), the SAME family as these PRs' authors, so they satisfy no cross-family
gate; and a fan-out of 8 children contends on state.db and dies. This talks to
the router directly with an explicit model id and refuses a same-family answer.

Failure model -- MEASURED 2026-10-08, do not guess:
  * 503 with a NON-EMPTY `candidates_considered` and `capacity_exhausted: true`
    is a real, TIME-VARYING provider-capacity burst. Measured: three lanes 503'd
    six times in a row on an IDENTICAL 5.2 KB prompt, and also 503'd on a 1.5 KB
    prompt -- so SIZE IS NOT THE VARIABLE. The same lanes had served 14 KB
    prompts an hour earlier. Retry across families and over time.
  * 503 with an EMPTY `candidates_considered` is a CONFIG gap (`no_candidate_lane`):
    no provider declares that model. No retry helps; probe the exact id.
  * 200 with an EMPTY completion means a reasoning lane spent its whole budget
    thinking. The fix is a BIGGER cap, not a smaller one. Measured: deepseek-flash
    returned 0 chars at max_tokens 3000/2500/2000 and produced a full verdict at
    16000 (4900 completion tokens).
  * 200 with text but no `VERDICT:` line is a PARTIAL run. Never publish it.

Usage:
  xfamily-review-sweep.py --prs "module:710,installer:83" [--publish] [--dry-run]
"""
import argparse, json, os, re, subprocess, sys, time, urllib.error, urllib.request

PROXY = "http://127.0.0.1:9099/v1/chat/completions"
QUOTA = "http://127.0.0.1:9099/quota"
REPOS = {
    "module": "OpenTollGate/tollgate-module-basic-go",
    "installer": "OpenTollGate/tollgate-installer",
}
# families that must never serve a review of these PRs (they wrote them)
AUTHOR_FAMILIES = ("glm", "zhipu")
LANES = ["kimi-k2.7-code", "minimax-m3:cloud", "deepseek/deepseek-v4-flash",
         "deepseek/deepseek-v4-pro", "kimi-k3"]
# ASCENDING: a reasoner that returns 0 chars needs MORE room, not less.
MT_LADDER = (16000, 8000)
ATTEMPTS = 3          # per lane; 503s are capacity bursts that clear
BACKOFF_S = 30
OUTDIR = os.path.expanduser("~/reports/reviews")
DIFF_CAP = 12000

ATTACKS = """
Attack it, don't bless it:
1. Does it DO what its title/commit says, verified by reading the diff — not the description?
2. Is any half of a paired change missing (SSID `!` writer+reader; a doc claiming behaviour another PR implements)?
3. Are the tests real RED->GREEN, or tautological/pinned to the implementation? Would any still pass if the logic were replaced by a constant?
4. What breaks on a FRESH flash / first-run box (cold start), with no network?
5. Does it contradict shipped code or docs (name file:line)?
6. Anything unverified by the author? Is that gap acceptable or a blocker?
Also construct a plausible wrong input the code would ACCEPT and a legitimate input it would REFUSE.
"""

PROMPT = """You are a COLD, ADVERSARIAL reviewer. You have no prior context. Falsify, do not praise.

## PR
{repo} #{n} — "{title}"
head {sha}  base {base}  files {files} (+{add}/-{del})

## Diff
```diff
{diff}
```
{attacks}
## Output contract (exactly)
```
VERDICT: APPROVED | APPROVED-WITH-NITS | CHANGES-REQUESTED
reviewer_model: <the model you are>
head_reviewed: {sha}
BLOCKERS:
  - <finding> [evidence: file:line or command output]
NITS:
  - ...
DOC CONTRADICTIONS:
  - <file:line> says X, should say Y
FALSIFICATION ATTEMPTS:
  - <attack> -> <result>
UNVERIFIED:
  - ...
```
OUTPUT ONLY the contract block. No preamble, no visible reasoning, no analysis prose —
thinking must not appear in the output. Every claim needs file:line or quoted output.
Never invent output. Keep the whole answer under 25 lines.
"""


def gh(*a, timeout=180):
    return subprocess.run(["gh", *a], capture_output=True, text=True, timeout=timeout)


def quota_line() -> str:
    """The quota window tells 'locked/size-limited' apart from 'capacity burst'."""
    try:
        with urllib.request.urlopen(QUOTA, timeout=15) as r:
            o = (json.load(r) or {}).get("ours", {})
        return (f"locked={o.get('locked')} window={o.get('locked_window')} "
                f"max_pct={o.get('max_pct')}")
    except Exception as e:  # noqa: BLE001
        return f"unreadable ({type(e).__name__})"


def classify_503(body: str) -> str:
    """config_gap | capacity | unknown -- read the BODY, not the headline.

    The headline ("all providers exhausted (flat router)") is boilerplate and
    tells you nothing; `candidates_considered` and `no_candidate_lane` do.
    """
    try:
        j = json.loads(body)
    except Exception:  # noqa: BLE001
        return "unknown"
    if j.get("no_candidate_lane") or not (j.get("candidates_considered") or []):
        return "config_gap"
    if j.get("capacity_exhausted"):
        return "capacity"
    return "unknown"


def ask(model, prompt, max_tokens):
    """-> (status, served, text, note) with status in {ok, 503, err}."""
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                       "max_tokens": max_tokens, "temperature": 0.2}).encode()
    req = urllib.request.Request(PROXY, data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer sk-local",
        # Requested family or fail closed — never a substituted sibling.
        "X-No-Class-Fallback": "1"})
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            resp = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        return "503", None, None, classify_503(raw) if e.code == 503 else f"http{e.code}"
    except Exception as e:  # noqa: BLE001
        return "err", None, None, f"{type(e).__name__}"
    served = str(resp.get("model"))
    text = (resp["choices"][0]["message"].get("content") or "").strip()
    u = resp.get("usage") or {}
    return "ok", served, text, f"out_tok={u.get('completion_tokens')} chars={len(text)}"


def is_cross_family(served: str) -> bool:
    """A reviewer must not share the author's model family (D-115).

    Measured 2026-10-08: a request for `glm-5.2` was served by `glm-5.3` --
    still the author's family. Judge the router's `served=` read-back, never
    the id you asked for.
    """
    return not any(f in (served or "").lower() for f in AUTHOR_FAMILIES)


def has_verdict(text: str) -> bool:
    """A review is only publishable if it carries a VERDICT line.

    Measured 2026-10-08: a reasoning lane can consume its whole completion
    budget and return a truncated dump with NO verdict. Publishing that as a
    review is a false record, so it is refused.
    """
    return bool(re.search(r"^\s*VERDICT\s*[:.]", text or "", re.M | re.I))


def stamp(text, served):
    lines = [l.rstrip() for l in (text or "").strip().splitlines()]
    if lines and re.match(r"^:\s*(APPROVE|REQUEST|REJECT)", lines[0], re.I):
        lines[0] = "VERDICT" + lines[0]
    out, done = [], False
    for l in lines:
        if re.match(r"^\s*reviewer_model\s*:", l, re.I):
            if not done:
                out.append(f"reviewer_model: {served}"); done = True
            continue
        out.append(l)
    if not done:
        i = next((k for k, l in enumerate(out) if l.strip().upper().startswith("VERDICT")), None)
        out.insert(0 if i is None else i + 1, f"reviewer_model: {served}")
    return "\n".join(out).strip() + "\n"


def pr_meta(repo, n):
    r = gh("api", f"repos/{repo}/pulls/{n}", "--jq",
           '{title:.title,sha:.head.sha,base:.base.sha,files:.changed_files,add:.additions,'
           'del:.deletions,state:.state}')
    return json.loads(r.stdout)


def pr_diff(repo, n):
    d = gh("pr", "diff", str(n), "--repo", repo).stdout
    if len(d) > DIFF_CAP:
        d = d[:DIFF_CAP] + "\n... [diff truncated] ...\n"
    return d


def review_one(kind, n, publish, dry):
    repo = REPOS[kind]
    m = pr_meta(repo, n)
    if m.get("state") != "open":
        print(f"#{n} {kind}: state={m.get('state')} — skip", flush=True)
        return None
    prompt = PROMPT.format(repo=repo, n=n, title=m["title"], sha=m["sha"][:12],
                           base=(m.get("base") or "")[:12], files=m.get("files"),
                           add=m.get("add"), **{"del": m.get("del")},
                           diff=pr_diff(repo, n), attacks=ATTACKS)
    print(f"#{n} {kind}: prompt {len(prompt)}B, head {m['sha'][:12]}", flush=True)
    if dry:
        print("    (dry-run)", flush=True)
        return None
    for model in LANES:
        for attempt in range(1, ATTEMPTS + 1):
            for mt in MT_LADDER:
                status, served, text, note = ask(model, prompt, mt)
                if status == "503":
                    print(f"    [{model}] mt={mt} 503 {note} (attempt {attempt})", flush=True)
                    if note == "config_gap":
                        print("    config gap — no provider declares this model; next lane",
                              flush=True)
                        break
                    # Capacity burst: SIZE IS NOT THE VARIABLE (measured 6/6 refusals on an
                    # identical prompt, and at 1.5 KB too), so burning the remaining caps on
                    # the same lane is pure waste. Sleep and retry the lane instead.
                    break
                if status != "ok":
                    print(f"    [{model}] mt={mt} {note}", flush=True)
                    continue
                print(f"    [{model}] mt={mt} served={served} {note}", flush=True)
                if not is_cross_family(str(served)):
                    print(f"    REJECTED same-family '{served}'", flush=True)
                    break
                if not text:
                    print("    empty completion (reasoning ate the cap) — raise the cap",
                          flush=True)
                    continue      # ascending ladder is exactly the fix
                if not has_verdict(text):
                    print("    REJECTED no VERDICT line (partial run)", flush=True)
                    continue
                out = os.path.join(OUTDIR, f"{repo.split('/')[-1]}-{n}-review-{served}.md")
                os.makedirs(OUTDIR, exist_ok=True)
                with open(out, "w", encoding="utf-8") as fh:
                    fh.write(f"head_reviewed: {m['sha']}\nrepo: {repo}\n\n{stamp(text, served)}")
                print(f"    VERDICT FILE: {out}", flush=True)
                if publish:
                    bd = os.path.join(OUTDIR, f".comment-{n}.md")
                    with open(bd, "w", encoding="utf-8") as fh:
                        fh.write("### Cross-family review\n\n"
                                 "_Replaces any earlier automated comment on this PR._\n\n"
                                 f"```\n{stamp(text, served)}```\n\nartifact: `{out}`\n")
                    r = gh("pr", "comment", str(n), "--repo", repo, "--body-file", bd)
                    print(f"    published: {r.stdout.strip() or r.stderr.strip()[:110]}", flush=True)
                return out
            time.sleep(BACKOFF_S if attempt < ATTEMPTS else 0)
    print(f"    NO cross-family review produced for #{n} (all lanes refused: retry later — "
          f"this is a capacity burst, not a dead pool)", flush=True)
    return None


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--prs", required=True, help='e.g. "module:745,installer:83"')
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--publish", action="store_true")
    a = ap.parse_args()
    print("quota before:", quota_line(), flush=True)
    results = []
    for spec in a.prs.split(","):
        kind, n = spec.split(":")
        try:
            results.append((spec, review_one(kind, int(n), a.publish, a.dry_run)))
        except Exception as e:  # noqa: BLE001
            print(f"{spec} ERROR {type(e).__name__}: {e}", flush=True)
            results.append((spec, None))
        time.sleep(2)
    print("quota after:", quota_line(), flush=True)
    print("\n=== SUMMARY ===")
    for spec, p in results:
        print(f"{spec}: {'OK ' + p if p else 'NO REVIEW'}")
    sys.exit(0 if all(p for _, p in results) else 1)
