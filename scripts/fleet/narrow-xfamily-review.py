#!/usr/bin/env python3
"""Narrow-question cross-family review for two PRs whose full-diff prompts make
every lane either 503 or return 0 content chars (reasoning eats the whole cap).

One closed question, <=12 lines of output -> the answer fits inside the lane ceiling.
"""
import json, os, re, subprocess, sys, urllib.request, urllib.error

PROXY = "http://127.0.0.1:9099/v1/chat/completions"
OUT = os.path.expanduser("~/reports/reviews")
LANES = ["deepseek/deepseek-v4-pro", "deepseek/deepseek-v4-flash", "kimi-k2.7-code",
         "minimax-m3:cloud", "kimi-k3"]
AUTHOR_FAMILIES = ("glm", "zhipu")

JOBS = [
    dict(kind="module", n=738,
         q="Does this change make an .ipk built from this branch SORT BEFORE the v0.6.0 final "
           "release in opkg's version comparison, so that an installed rc1 can upgrade to the "
           "final? State the exact ordering rule you rely on. If the diff does not show the "
           "version string or the sort logic, say UNVERIFIABLE and name what you would need."),
    dict(kind="installer", n=83,
         q="Does this diff actually fix the cold-start failure where the FIRST install run fails "
           "on uplink/DNS and only a second run succeeds? Identify the gate that was waiting on "
           "nothing, and say whether the new wait is bounded and correct. If the diff does not "
           "show the changed gate, say UNVERIFIABLE."),
]
REPOS = {"module": "OpenTollGate/tollgate-module-basic-go",
         "installer": "OpenTollGate/tollgate-installer"}

HEADER = """Cold, adversarial review — answer ONE question, nothing else.

PR: {repo} #{n}  head {sha}
Question: {q}

Diff (may be truncated):
```diff
{diff}
```
Output EXACTLY this, at most 12 lines, no reasoning prose:
VERDICT: APPROVED | CHANGES-REQUESTED
reviewer_model: <the model you are>
head_reviewed: {sha8}
ANSWER: <=6 lines citing file:line
BLOCKERS: <=3 bullets, or "none"
"""


def gh(*a, timeout=180):
    return subprocess.run(["gh", *a], capture_output=True, text=True, timeout=timeout)


def meta(repo, n):
    r = gh("api", f"repos/{repo}/pulls/{n}", "--jq", '{title:.title,sha:.head.sha,state:.state}')
    return json.loads(r.stdout)


def diff_for(repo, n, cap=6000):
    d = gh("pr", "diff", str(n), "--repo", repo).stdout
    return d[:cap] + ("\n... [diff truncated] ...\n" if len(d) > cap else "")


def ask(model, prompt, mt):
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                       "max_tokens": mt, "temperature": 0.2}).encode()
    req = urllib.request.Request(PROXY, data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer sk-local",
        # Family-invariant review: served or fail closed, never cross-family.
        "X-No-Class-Fallback": "1", "X-Task-Type": "review"})
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"    [{model}] HTTP {e.code}", flush=True); return None, None
    except Exception as e:  # noqa: BLE001
        print(f"    [{model}] {type(e).__name__}: {str(e)[:90]}", flush=True); return None, None
    served = str(d.get("model"))
    txt = (d["choices"][0]["message"].get("content") or "").strip()
    print(f"    [{model}] served={served} out={d.get('usage',{}).get('completion_tokens')} chars={len(txt)}",
          flush=True)
    return served, txt


for j in JOBS:
    repo = REPOS[j["kind"]]; n = j["n"]
    m = meta(repo, n)
    if m.get("state") != "open":
        print(f"#{n}: {m.get('state')} — skip", flush=True); continue
    prompt = HEADER.format(repo=repo, n=n, sha=m["sha"], sha8=m["sha"][:12],
                           q=j["q"], diff=diff_for(repo, n))
    print(f"#{n}: prompt {len(prompt)}B head {m['sha'][:12]}", flush=True)
    got = False
    for model in LANES:
        for mt in (3000, 2000):
            served, txt = ask(model, prompt, mt)
            if not served or not txt:
                continue
            if any(f in served.lower() for f in AUTHOR_FAMILIES):
                print("    same-family -> reject", flush=True); continue
            if not re.search(r"^\s*VERDICT\s*[:.]", txt, re.M | re.I):
                print("    no VERDICT line -> reject", flush=True); continue
            p = os.path.join(OUT, f"{repo.split('/')[-1]}-{n}-review-{served}.md")
            open(p, "w").write(f"head_reviewed: {m['sha']}\nrepo: {repo}\n\n{txt}\n")
            body = ("### Cross-family review — narrow question (corrected)\n\n"
                    "_An earlier automated comment on this PR was a truncated partial run with no "
                    "`VERDICT:` line. This replaces it._\n\n"
                    f"**Question asked:** {j['q']}\n\n```\n{txt}\n```\n\nartifact: `{p}`\n")
            bf = f"/tmp/narrow-{n}.md"; open(bf, "w").write(body)
            r = gh("pr", "comment", str(n), "--repo", repo, "--body-file", bf)
            print(f"    VERDICT: {p}\n    published: {r.stdout.strip() or r.stderr.strip()[:110]}", flush=True)
            got = True
            break
        if got:
            break
    if not got:
        print(f"    NO cross-family review for #{n}", flush=True)
