#!/usr/bin/env python3
"""consolidation_surface.py — turn stranded branches into reviewable work.

Modes
-----
open-clean-prs
    For every stranded branch classified ``ahead_clean`` (ahead of default, no
    open PR, behind 0), open a **draft** PR (one per branch). Maintainer repos:
    PR in the repo. Non-maintainer repos: ensure a ``example-user`` fork, push
    the branch to it, and open the draft PR in the fork (nothing sent upstream).

analyze-diverged
    For every stranded ``diverged`` branch, clone the repo once and produce a
    deterministic per-branch recommendation: archive tag, unique commits,
    diffstat, test-merge conflict map, already-upstream check, existing/closed
    PR, and a concrete merge recipe. **No PRs** are opened for diverged branches.

all
    open-clean-prs, then analyze-diverged (used by the weekly timer).

Safety
------
* Draft PRs only; this script never merges.
* Maintainer check via ``.permissions.maintain`` / ``.permissions.admin``.
* No LLM workers; no Hermes gateway required.
* Idempotent: an existing open PR (same head) is never duplicated.
* The analysis is read-only against GitHub; clones are local and reused.

Config
------
``state/fleet/repo_consolidation.yaml`` → ``surface:`` (see ``DEFAULTS``).
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
REPORTS = Path(os.path.expanduser("~/reports"))
CONFIG_CANDIDATES = [
    os.path.expanduser("~/hermes-orchestration/state/fleet/repo_consolidation.yaml"),
    str(HERMES / "bot" / "repo_consolidation.yaml"),
]
HERMES_BIN = os.environ.get("HERMES_BIN", "hermes")

# GitHub handles that own the repos we work in. A repo owned by one of these is
# OURS: merged as soon as it is tested and working, no draft PR. Drafts are for
# repos someone else controls. Keep this in sync with the operator's rule; it is
# ownership, not a credential check (the active token may be either handle).
OWN_HANDLES = frozenset({"fleet", "example-user"})

DEFAULTS = {
    "enabled": True,
    "scope": [],
    "open_draft_prs": True,
    # Draft PRs are reserved for repos we do NOT control. In a repo we maintain
    # (fleet / example-user — i.e. `is_maintainer()`), a finished + tested
    # PR should be ready for review and merge. A draft there reads as timidity
    # and keeps our own work from landing. `draft: true` forces drafts
    # everywhere; `draft: false` disables them everywhere.
    "draft": "auto",
    "require_maintainer": True,
    "fork_if_not_maintainer": True,
    "labels": ["consolidation", "needs-review"],
    "max_prs_per_run": 50,
    "pr_throttle_seconds": 5,
    "analyze_diverged": True,
    "max_analyze_branches": 500,
    "needs_human_conflicts": 20,
    "analysis_root": "~/.hermes/quarantine/consolidation-analysis",
    "reports_dir": "~/reports/conflicts",
}


def is_own_repo(info):
    """True when the target repo is OURS, per the operator's ownership rule.

    Ours = a repo that fleet or example-user owns or maintains. Two checks
    because neither alone is sufficient:

    * ``owner`` in the handle list — the repo belongs to one of our accounts,
      so we can merge there regardless of which token is currently active.
      Without this, a repo owned by fleet reads as "guest" whenever the
      running credential is example-user.
    * ``.permissions.maintain`` / ``.admin`` — we can merge even though someone
      else owns it (an org repo we are a maintainer of, or an upstream that has
      granted us rights).

    Anything else is a repo we are a GUEST in — the case that legitimately gets
    a draft PR.
    """
    info = info or {}
    owner = ((info.get("owner") or {}).get("login")
             or info.get("full_name", "").split("/")[0]
             or "").lower()
    return owner in OWN_HANDLES or is_maintainer(info)


def resolve_draft(policy, own_repo):
    """Whether this PR should be opened as a draft.

    ``policy`` is the configured ``draft`` value; ``own_repo`` says whether we
    control the target (maintainer/admin on it, or a fork we pushed to —
    ``target["fork"] is True`` means the branch went to OUR fork, so the PR is
    ours to manage).

    ``"auto"`` (the default) is the policy that matters: draft only where we are
    a guest. Anything else is an explicit operator override and is honoured
    verbatim.
    """
    if isinstance(policy, str):
        low = policy.strip().lower()
        if low == "auto":
            return not own_repo
        if low in ("true", "yes", "on", "1"):
            return True
        if low in ("false", "no", "off", "0"):
            return False
        return not own_repo          # unknown value -> safest policy
    return bool(policy) if policy is not None else (not own_repo)


# ---------------------------------------------------------------------------
# small process / API helpers
# ---------------------------------------------------------------------------
def _run(args, *, input_text=None, timeout=180, cwd=None):
    return subprocess.run(
        args, input=input_text, cwd=cwd, capture_output=True, text=True,
        timeout=timeout,
    )


def gh(args, *, paginate=False, timeout=120):
    cmd = ["gh", "api"] + list(args)
    if paginate:
        cmd.append("--paginate")
    r = _run(cmd, timeout=timeout)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def repo_info(owner, repo):
    return gh([f"repos/{owner}/{repo}"])


def is_maintainer(info):
    perms = (info or {}).get("permissions") or {}
    return bool(perms.get("maintain") or perms.get("admin"))


def branch_ref_sha(owner, repo, branch):
    j = gh([f"repos/{owner}/{repo}/git/ref/heads/{branch}"])
    return ((j or {}).get("object") or {}).get("sha")


def fork_has_branch(fork_owner, fork_repo, branch):
    return gh([f"repos/{fork_owner}/{fork_repo}/git/ref/heads/{branch}"]) is not None


def ensure_fork(owner, repo, fork_owner="example-user"):
    """Ensure a fork exists and return its target info, or None."""
    info = repo_info(fork_owner, repo)
    if not info:
        fork_url = f"{owner}/{repo}"
        _run(["gh", "repo", "fork", fork_url, "--clone=false",
              "--remote=false"], timeout=300)
        info = repo_info(fork_owner, repo)
    if not info:
        return None
    return {
        "owner": fork_owner,
        "repo": repo,
        "default": info.get("default_branch") or "main",
        "fork": True,
    }


def ensure_branch_in_fork(up_owner, up_repo, fork_owner, fork_repo, branch):
    """Make ``branch`` available in the fork. API ref first, temp clone fallback."""
    if fork_has_branch(fork_owner, fork_repo, branch):
        return True
    sha = branch_ref_sha(up_owner, up_repo, branch)
    if not sha:
        return False
    r = _run(["gh", "api", f"repos/{fork_owner}/{fork_repo}/git/refs",
              "-f", f"ref=refs/heads/{branch}", "-f", f"sha={sha}"], timeout=120)
    if r.returncode == 0:
        return True
    tmp = tempfile.mkdtemp(prefix="surface-fork-")
    try:
        if _run(["git", "clone", "--quiet",
                 f"https://github.com/{fork_owner}/{fork_repo}.git", tmp],
                timeout=1200).returncode != 0:
            return False
        if _run(["git", "-C", tmp, "fetch", "--quiet",
                 f"https://github.com/{up_owner}/{up_repo}.git", branch],
                timeout=1200).returncode != 0:
            return False
        return _run(["git", "-C", tmp, "push", "--quiet", "origin",
                     f"FETCH_HEAD:refs/heads/{branch}"], timeout=1200).returncode == 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def existing_open_pr(owner, repo, head):
    pulls = gh([f"repos/{owner}/{repo}/pulls?state=open&per_page=100"],
               paginate=True) or []
    for p in pulls:
        if (p.get("head") or {}).get("ref") == head:
            return p
    return None


def create_draft_pr(owner, repo, base, head, title, body, labels, draft=True):
    existing = existing_open_pr(owner, repo, head)
    if existing:
        return {"status": "exists", "url": existing.get("html_url")}
    cmd = ["gh", "pr", "create", "--repo", f"{owner}/{repo}",
           "--base", base, "--head", head, "--title", title,
           "--body-file", "-"]
    if draft:
        cmd.append("--draft")
    last_err = ""
    for attempt in range(6):
        r = _run(cmd, input_text=body, timeout=300)
        if r.returncode == 0:
            url = ""
            for line in reversed((r.stdout or "").strip().splitlines()):
                if line.startswith("http"):
                    url = line.strip()
                    break
            if labels and url:
                for label in labels:
                    _run(["gh", "pr", "edit", url, "--add-label", label], timeout=60)
            return {"status": "created", "url": url}
        last_err = (r.stderr or r.stdout or "").strip()
        low = last_err.lower()
        if ("secondary rate limit" in low or "submitted too quickly" in low
                or "rate limit" in low):
            time.sleep(60 * (attempt + 1))
            continue
        break
    return {"status": "failed", "error": last_err[:600]}


def commit_subjects(owner, repo, base, branch, limit=20):
    j = gh([f"repos/{owner}/{repo}/compare/{base}...{branch}"])
    if not isinstance(j, dict):
        return []
    out = []
    for c in (j.get("commits") or [])[-limit:]:
        sha = (c.get("sha") or "")[:8]
        msg = ((c.get("commit") or {}).get("message") or "").splitlines()
        out.append(f"`{sha}` {msg[0] if msg else ''}".strip())
    return out


def archive_tag(branch):
    return "archive/" + branch.replace("/", "-")


def build_pr_body(owner, repo, default, branch, ahead, behind):
    commits = commit_subjects(owner, repo, default, branch)
    lines = [
        f"Consolidation draft PR for `{branch}`.",
        "",
        f"- Archive tag: `{archive_tag(branch)}`",
        f"- Ahead: {ahead}; behind: {behind}",
        f"- Base: `{default}`",
        "",
        "This is a **clean ahead branch** (no merge conflicts at report time). "
        "The PR is a draft for review; no force-push, no auto-merge.",
        "",
        "### Commits",
    ]
    lines.extend(f"- {c}" for c in commits) if commits else lines.append("_commit list unavailable_")
    lines += [
        "",
        "Opened by `consolidation_surface.py`; see "
        "`docs/RUNBOOK-consolidation-surface.md`.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# report selection
# ---------------------------------------------------------------------------
def load_config(path=None):
    candidates = [path] if path else CONFIG_CANDIDATES
    for p in candidates:
        if p and os.path.exists(p):
            try:
                data = yaml.safe_load(open(p)) if yaml else json.load(open(p))
            except Exception:
                continue
            return data or {}
    return {}


def surface_config(cfg):
    raw = (cfg or {}).get("surface") or {}
    out = dict(DEFAULTS)
    out.update(raw)
    return out


def latest_report(path=None):
    if path:
        return Path(path)
    matches = sorted(glob.glob(str(REPORTS / "repo-consolidation-*.json")))
    return Path(matches[-1]) if matches else None


def select_candidates(report, scope, kind):
    out = []
    for key, v in (report.get("repos") or {}).items():
        if scope and key not in scope:
            continue
        owner, repo, default = v.get("owner"), v.get("repo"), v.get("default")
        if not owner or not repo or not default:
            continue
        for b in v.get("branches") or []:
            if b.get("ahead", 0) <= 0 or b.get("pr"):
                continue
            if b.get("kind") != kind:
                continue
            out.append({
                "key": key, "owner": owner, "repo": repo, "default": default,
                "branch": b["branch"], "ahead": b.get("ahead", 0),
                "behind": b.get("behind", 0),
                "archive": archive_tag(b["branch"]),
                "boards": v.get("boards") or [],
            })
    return out


# ---------------------------------------------------------------------------
# mode: open-clean-prs
# ---------------------------------------------------------------------------
def cmd_open_clean_prs(args, cfg, report, surface):
    scope = set(args.only.split(",")) if args.only else set(surface.get("scope") or [])
    candidates = select_candidates(report, scope, "ahead_clean")
    max_prs = args.max_prs or int(surface.get("max_prs_per_run") or 50)
    throttle = float(surface.get("pr_throttle_seconds") or 5)
    labels = list(surface.get("labels") or ["consolidation", "needs-review"])
    draft = bool(surface.get("draft", True))
    require = bool(surface.get("require_maintainer", True))
    fork_if = bool(surface.get("fork_if_not_maintainer", True))

    if not surface.get("open_draft_prs", True):
        print(json.dumps({"mode": "open-clean-prs", "skipped": "open_draft_prs=false"}))
        return 0

    if args.dry_run:
        print(json.dumps({
            "mode": "open-clean-prs", "candidates": len(candidates),
            "max_prs": max_prs,
            "branches": [f"{c['owner']}/{c['repo']}#{c['branch']}" for c in candidates],
        }, indent=1))
        return 0

    results = []
    created = exists = failed = skipped = 0
    for c in candidates[:max_prs]:
        target = c
        # Ownership decides draft-vs-ready (see resolve_draft). A repo we
        # maintain is ours: the PR should be ready for review. A fork we pushed
        # to is also ours. Anything else is a guest repo -> draft.
        own_repo = False
        if require:
            info = repo_info(c["owner"], c["repo"])
            own_repo = is_own_repo(info)
            if not own_repo:
                if not fork_if:
                    results.append({"repo": c["repo"], "branch": c["branch"],
                                    "status": "skipped", "reason": "not-maintainer"})
                    skipped += 1
                    continue
                fk = ensure_fork(c["owner"], c["repo"])
                if not fk or not ensure_branch_in_fork(
                        c["owner"], c["repo"], fk["owner"], fk["repo"], c["branch"]):
                    results.append({"repo": c["repo"], "branch": c["branch"],
                                    "status": "skipped", "reason": "fork-unavailable"})
                    skipped += 1
                    continue
                target = {**c, "owner": fk["owner"], "repo": fk["repo"],
                          "default": fk["default"], "fork": True}
                own_repo = True      # the PR now lives in OUR fork
        else:
            # require_maintainer off: we do not know, so keep the old behaviour
            # only when draft is explicitly forced. "auto" must stay cautious.
            own_repo = False
        pr_draft = resolve_draft(draft, own_repo)
        body = build_pr_body(c["owner"], c["repo"], c["default"], c["branch"],
                             c["ahead"], c["behind"])
        title = f"consolidation: {c['branch']} -> {c['default']}"
        res = create_draft_pr(target["owner"], target["repo"], target["default"],
                              c["branch"], title, body, labels, draft=pr_draft)
        res.update({"repo": f"{target['owner']}/{target['repo']}",
                    "branch": c["branch"], "fork": bool(target.get("fork")),
                    "draft": pr_draft})
        results.append(res)
        if res["status"] == "created":
            created += 1
        elif res["status"] == "exists":
            exists += 1
        else:
            failed += 1
        time.sleep(throttle)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out = {
        "mode": "open-clean-prs", "stamp": stamp, "candidates": len(candidates),
        "created": created, "exists": exists, "failed": failed, "skipped": skipped,
        "results": results,
    }
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"consolidation-surface-clean-prs-{stamp}.json"
    json.dump(out, open(path, "w"), indent=2)
    print(json.dumps({k: out[k] for k in ("candidates", "created", "exists",
                                         "failed", "skipped")}, indent=1))
    print("report:", path)
    return 0 if failed == 0 else 1


# ---------------------------------------------------------------------------
# mode: analyze-diverged
# ---------------------------------------------------------------------------
def _git(repo_dir, args, timeout=300):
    return _run(["git", "-C", str(repo_dir)] + list(args), timeout=timeout)


def conflict_files(repo_dir, base_ref, branch_ref):
    """Return (conflict_paths, clean_merge) using a throw-away worktree."""
    wt = Path(tempfile.mkdtemp(prefix="surface-merge-"))
    try:
        r = _run(["git", "-C", str(repo_dir), "worktree", "add", "--detach",
                  str(wt), base_ref], timeout=300)
        if r.returncode != 0:
            return [], False
        merge = _run(["git", "-C", str(wt), "merge", "--no-commit", "--no-ff",
                      branch_ref], timeout=600)
        conflicts = []
        if merge.returncode != 0:
            d = _run(["git", "-C", str(wt), "diff", "--name-only",
                      "--diff-filter=U"], timeout=120)
            conflicts = [x for x in (d.stdout or "").splitlines() if x.strip()]
        _run(["git", "-C", str(wt), "merge", "--abort"], timeout=120)
        _run(["git", "-C", str(wt), "reset", "--hard"], timeout=120)
        _run(["git", "-C", str(wt), "clean", "-fd"], timeout=120)
        return conflicts, merge.returncode == 0
    finally:
        _run(["git", "-C", str(repo_dir), "worktree", "remove", "--force",
              str(wt)], timeout=120)
        shutil.rmtree(wt, ignore_errors=True)


def classify_diverged(port_shas, conflicts, ahead, needs_human_conflicts):
    if not port_shas:
        return "superseded"
    if not conflicts:
        return "merge-clean"
    if len(conflicts) > needs_human_conflicts or ahead > 100:
        return "needs-human"
    return "port-subset"


def recommendation(cls, branch, default, port_shas, conflicts):
    if cls == "superseded":
        return ("All commits are already in default (git cherry); close/archive "
                "the branch.")
    if cls == "merge-clean":
        return (f"Test merge is clean; rebase or merge onto `{default}` and run "
                "the repo's CI.")
    if cls == "port-subset":
        return (f"Conflicts present; cherry-pick the non-upstream commits onto a "
                f"fresh branch from `{default}`, then resolve the listed files.")
    return ("Large/core conflict; manual port with the conflict map. Consider "
            "splitting the branch into smaller feature PRs.")


def recipe(branch, default, port_shas, conflicts):
    lines = [
        f"git checkout -b port/{branch.replace('/', '-')} origin/{default}",
        "git cherry-pick " + " ".join(s[:12] for s in port_shas),
    ]
    if conflicts:
        lines.append("# resolve: " + ", ".join(conflicts[:20]) +
                     (" ..." if len(conflicts) > 20 else ""))
    lines.append("# run the repo's tests, then open a PR (draft first if unsure)")
    return "\n".join(lines)


def _pr_map(owner, repo):
    pulls = gh([f"repos/{owner}/{repo}/pulls?state=all&per_page=100"],
               paginate=True) or []
    out = {}
    for p in pulls:
        head = (p.get("head") or {}).get("ref")
        if not head:
            continue
        out.setdefault(head, []).append({
            "number": p.get("number"), "state": p.get("state"),
            "draft": p.get("draft"), "url": p.get("html_url"),
            "title": p.get("title"),
        })
    return out


def cmd_analyze_diverged(args, cfg, report, surface):
    scope = set(args.only.split(",")) if args.only else set(surface.get("scope") or [])
    candidates = select_candidates(report, scope, "diverged")
    max_branches = args.max_branches or int(surface.get("max_analyze_branches") or 500)
    needs_human = int(surface.get("needs_human_conflicts") or 20)
    analysis_root = Path(os.path.expanduser(
        surface.get("analysis_root") or "~/.hermes/quarantine/consolidation-analysis"))
    reports_dir = Path(os.path.expanduser(
        surface.get("reports_dir") or "~/reports/conflicts"))
    analysis_root.mkdir(parents=True, exist_ok=True)
    reports_dir.mkdir(parents=True, exist_ok=True)

    groups = {}
    for c in candidates[:max_branches]:
        groups.setdefault((c["key"], c["owner"], c["repo"], c["default"]), []).append(c)

    if args.dry_run:
        print(json.dumps({
            "mode": "analyze-diverged", "candidates": len(candidates),
            "groups": [{"key": k, "branches": len(v)} for (k, _, _, _), v in groups.items()],
        }, indent=1))
        return 0

    all_out = {}
    for (key, owner, repo, default), rows in groups.items():
        repo_dir = analysis_root / f"{owner}__{repo}"
        if not (repo_dir / ".git").exists():
            r = _run(["git", "clone", "--quiet",
                      f"https://github.com/{owner}/{repo}.git", str(repo_dir)],
                     timeout=1800)
            if r.returncode != 0:
                print(f"{key}: clone failed: {(r.stderr or '')[:200]}", file=sys.stderr)
                continue
        else:
            _run(["git", "-C", str(repo_dir), "fetch", "--quiet", "--all",
                  "--prune", "--tags"], timeout=900)

        prs = _pr_map(owner, repo)
        base_ref = f"origin/{default}"
        out_rows = []
        for c in rows:
            branch = c["branch"]
            branch_ref = f"origin/{branch}"
            if _git(repo_dir, ["rev-parse", "--verify", "--quiet", branch_ref]).returncode != 0:
                _git(repo_dir, ["fetch", "origin", branch], timeout=600)
            if _git(repo_dir, ["rev-parse", "--verify", "--quiet", branch_ref]).returncode != 0:
                out_rows.append({
                    "branch": branch, "ahead": c["ahead"], "behind": c["behind"],
                    "class": "missing", "conflicts": [],
                    "prs": prs.get(branch, []), "archive": c["archive"],
                    "recommendation": "Branch ref not found on the remote; it may "
                                      "have been deleted. The archive tag is the record.",
                })
                continue
            log = _git(repo_dir, ["log", "--oneline", "--no-decorate",
                                  f"{base_ref}..{branch_ref}"])
            commits = [x for x in (log.stdout or "").splitlines() if x.strip()]
            cherry = _git(repo_dir, ["cherry", base_ref, branch_ref])
            port = []
            upstream = []
            for line in (cherry.stdout or "").splitlines():
                if line.startswith("+ "):
                    port.append(line[2:].strip())
                elif line.startswith("- "):
                    upstream.append(line[2:].strip())
            conflicts, clean = conflict_files(repo_dir, base_ref, branch_ref)
            cls = classify_diverged(port, conflicts, c["ahead"], needs_human)
            row = {
                "branch": branch, "ahead": c["ahead"], "behind": c["behind"],
                "class": cls, "conflicts": conflicts,
                "commits": commits[:40], "port_shas": port,
                "upstream_shas": upstream, "prs": prs.get(branch, []),
                "archive": c["archive"],
                "recommendation": recommendation(cls, branch, default, port, conflicts),
                "recipe": recipe(branch, default, port, conflicts),
            }
            out_rows.append(row)
            print(f"{key} {branch}: {cls} conflicts={len(conflicts)} port={len(port)}",
                  flush=True)

        # write JSON + markdown
        out = {
            "repo": f"{owner}/{repo}", "key": key, "default": default,
            "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "counts": {},
            "branches": out_rows,
        }
        for r in out_rows:
            out["counts"][r["class"]] = out["counts"].get(r["class"], 0) + 1
        json_path = reports_dir / f"{key}-analysis.json"
        json.dump(out, open(json_path, "w"), indent=2)

        lines = [
            f"# Diverged-branch analysis — {key}",
            "",
            f"- Repo: `{owner}/{repo}` (default `{default}`)",
            f"- Generated: {out['generated']}",
            f"- Branches: {len(out_rows)}",
            f"- Classes: " + ", ".join(f"{k}={v}" for k, v in sorted(out["counts"].items())),
            "",
            "All original tips remain checkoutable from the `archive/*` tags.",
            "No PRs are opened for diverged branches by this analysis.",
            "",
            "## Summary",
            "",
            "| branch | ahead | behind | class | conflicts | archive tag | recommendation |",
            "| --- | ---: | ---: | --- | ---: | --- | --- |",
        ]
        for r in sorted(out_rows, key=lambda x: (x["class"], -x["ahead"], x["branch"])):
            lines.append(
                f"| `{r['branch']}` | {r['ahead']} | {r['behind']} | "
                f"{r['class']} | {len(r['conflicts'])} | `{r['archive']}` | "
                f"{r['recommendation'].split('.')[0]}. |"
            )
        detail = [r for r in out_rows if r["class"] in ("port-subset", "needs-human")]
        detail.sort(key=lambda x: (-x["ahead"], x["branch"]))
        lines += ["", "## Port recipes (top 50 by ahead)", ""]
        for r in detail[:50]:
            lines += [
                f"### `{r['branch']}` — {r['class']}",
                "",
                f"- ahead {r['ahead']} / behind {r['behind']}; "
                f"archive `{r['archive']}`",
                f"- PRs: " + (", ".join(
                    f"#{p['number']} {p['state']}" for p in r["prs"]) or "none"),
                "",
                "```bash",
                r["recipe"],
                "```",
                "",
            ]
        md_path = reports_dir / f"{key}-analysis.md"
        md_path.write_text("\n".join(lines))
        all_out[key] = {"json": str(json_path), "md": str(md_path),
                        "counts": out["counts"], "branches": len(out_rows)}
        print(f"{key}: {out['counts']} -> {md_path}")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    summary_path = REPORTS / f"consolidation-surface-analysis-{stamp}.json"
    json.dump({"stamp": stamp, "repos": all_out}, open(summary_path, "w"), indent=2)
    print("summary:", summary_path)
    return 0


# ---------------------------------------------------------------------------
# card updates (best-effort; never fails the analysis)
# ---------------------------------------------------------------------------
def _kanban(args, timeout=60):
    return _run([HERMES_BIN, "kanban"] + list(args), timeout=timeout)


def find_card(board, repo):
    r = _kanban(["--board", board, "list", "--json"])
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout)
    except Exception:
        return None
    tasks = data if isinstance(data, list) else data.get("tasks", [])
    for t in tasks:
        if f"LANDING: {repo}" in (t.get("title") or ""):
            return t
    return None


def update_card(board, repo, comment, move_review=True):
    card = find_card(board, repo)
    if not card:
        return "missing"
    task_id = card.get("id")
    if not task_id:
        return "missing-id"
    _kanban(["--board", board, "comment", task_id, comment[:4000]])
    if not move_review:
        return "commented"
    show = _kanban(["--board", board, "show", task_id, "--json"])
    status = ""
    try:
        d = json.loads(show.stdout)
        status = (d.get("task") or {}).get("status") or d.get("status") or ""
    except Exception:
        pass
    if status == "blocked":
        _kanban(["--board", board, "unblock", task_id])
        status = "ready"
    if status in ("blocked", "ready", "todo", "triage", "scheduled"):
        _kanban(["--board", board, "request-review", task_id,
                 "--summary", comment[:2000]])
        return "moved-review"
    return status or "commented"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mode", choices=["open-clean-prs", "analyze-diverged", "all"],
                    required=True)
    ap.add_argument("--config", default=None)
    ap.add_argument("--report", default=None)
    ap.add_argument("--only", default="", help="comma-separated report repo keys")
    ap.add_argument("--max-prs", type=int, default=0)
    ap.add_argument("--max-branches", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--update-cards", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    surface = surface_config(cfg)
    if not surface.get("enabled", True):
        print(json.dumps({"skipped": "surface.enabled=false"}))
        return 0
    rp = latest_report(args.report)
    if not rp or not rp.exists():
        print("consolidation-surface: no consolidation report found", file=sys.stderr)
        return 2
    report = json.load(open(rp))
    print(f"report: {rp}")

    rc = 0
    if args.mode in ("open-clean-prs", "all"):
        rc = cmd_open_clean_prs(args, cfg, report, surface) or rc
    if args.mode in ("analyze-diverged", "all"):
        rc = cmd_analyze_diverged(args, cfg, report, surface) or rc
        if args.update_cards and not args.dry_run:
            # best-effort: comment + move the card for each in-scope repo
            for key, v in (report.get("repos") or {}).items():
                if args.only and key not in set(args.only.split(",")):
                    continue
                boards = v.get("boards") or []
                if not boards:
                    continue
                summary_path = Path(os.path.expanduser(
                    surface.get("reports_dir") or "~/reports/conflicts")) / f"{key}-analysis.md"
                if not summary_path.exists():
                    continue
                counts = ""
                try:
                    j = json.load(open(summary_path.with_suffix(".json")))
                    counts = ", ".join(f"{k}={n}" for k, n in sorted(j["counts"].items()))
                except Exception:
                    pass
                comment = (f"Consolidation surface updated: {counts}. "
                           f"Analysis: `{summary_path}`. Clean-branch draft PRs "
                           f"are listed in ~/reports/consolidation-surface-clean-prs-*.json.")
                print(f"card {key}: {update_card(boards[0], key, comment)}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
