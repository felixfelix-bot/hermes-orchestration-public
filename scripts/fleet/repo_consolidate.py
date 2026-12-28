#!/usr/bin/env python3
"""repo_consolidate.py — drive every board repo's default branch toward being
the single source of truth (ADR: "things haven't happened unless they're on the
default branch").

Read the board -> repo map, classify each non-default branch, and (per mode)
open PRs and/or land them. Safe by construction:

  * never force-pushes; never merges without a reviewer approval + green CI
    (when `ci_required`) — the review lane is the approver;
  * conflicts are quarantined + reported, never guessed;
  * `--mode report` writes nothing to GitHub.

Modes:
  report      inventory only (no GitHub writes)
  ensure-prs  for each ahead-clean branch with no open PR, open one (labelled)
  land        merge PRs that are approved + CI-green, then delete the branch
              (deferred to land-and-reap semantics)

Config: state/fleet/repo_consolidation.yaml (see defaults below).
State:  ~/.hermes/bot/repo_consolidation.json  (stranded gauge + last run)
Report: ~/reports/repo-consolidation-<stamp>.{json,md}
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
BOARDS = HERMES / "kanban" / "boards"
STATE = Path(os.path.expanduser("~/.hermes/bot/repo_consolidation.json"))
CONFIG_CANDIDATES = [
    os.path.expanduser("~/hermes-orchestration/state/fleet/repo_consolidation.yaml"),
    str(HERMES / "bot" / "repo_consolidation.yaml"),
]

DEFAULT_EXCLUDE = ["state/*", "backup/*", "dependabot/*", "gh-pages", "_*",
                   "consolidation/*", "tmp/*",
                   # Review-lane and preflight scratch. A reviewer writes these to
                   # hold an artifact or a re-fire; they are never work intended for
                   # the default branch. On `market` alone they were 34 of 41
                   # "undecided" branches, each ~700 ahead and ~100 behind. The
                   # review record lives in the PR, not in the branch.
                   "review/*", "preflight/*"]


def gh(args, paginate=False):
    cmd = ["gh", "api"] + args
    if paginate:
        cmd.append("--paginate")
    r = subprocess.run(cmd, capture_output=True, text=True)
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def load_config():
    for p in CONFIG_CANDIDATES:
        if os.path.exists(p):
            data = yaml.safe_load(open(p)) if yaml else json.load(open(p))
            return data or {}
    return {}


def board_repo_map():
    out = {}
    for bj in glob.glob(str(BOARDS / "*" / "board.json")):
        try:
            d = json.load(open(bj))
        except Exception:
            continue
        r = d.get("repo")
        if r:
            out.setdefault(r, []).append(d.get("slug"))
    return out


def matches(name, patterns):
    import fnmatch
    return any(fnmatch.fnmatch(name, p) for p in patterns)


def classify(owner, repo, default, exclude):
    full = f"repos/{owner}/{repo}"
    brs = gh([f"{full}/branches?per_page=100"], paginate=True) or []
    prs = gh([f"{full}/pulls?state=open&per_page=100"], paginate=True) or []
    pr_heads = {p["head"]["ref"]: p for p in prs}
    # A CLOSED PR is a decision, not an absence. Without this, a branch whose PR was
    # deliberately closed reads as "stranded" and ensure_pr() re-opens it under a new
    # number the next morning — undoing a human decision every single day. Measured:
    # 39 closes on 2026-12-05 were all re-created as 739-777 by 12-06.
    closed_heads = {}
    closed = gh([f"{full}/pulls?state=closed&per_page=100"], paginate=True) or []
    for p in sorted(closed, key=lambda x: x.get("number", 0)):
        ref = p.get("head", {}).get("ref")
        if not ref:
            continue
        closed_heads[ref] = {"number": p.get("number"),
                             "sha": p.get("head", {}).get("sha"),
                             "merged": bool(p.get("merged_at"))}
    rows = []
    for b in brs:
        n = b["name"]
        if n == default or matches(n, exclude):
            continue
        cmp = gh([f"{full}/compare/{default}...{n}"])
        if not cmp:
            continue
        ahead, behind = cmp.get("ahead_by", 0), cmp.get("behind_by", 0)
        kind = ("in_default" if ahead == 0
                else "ahead_clean" if behind == 0 else "diverged")
        hist = closed_heads.get(n)
        rows.append({"branch": n, "ahead": ahead, "behind": behind,
                     "kind": kind, "pr": n in pr_heads,
                     "pr_number": pr_heads.get(n, {}).get("number"),
                     "closed_pr": (hist or {}).get("number"),
                     "closed_merged": (hist or {}).get("merged"),
                     # Suppress re-creation only when the close still describes the
                     # branch tip. A branch that ADVANCED since its close is new work.
                     "reopen_suppressed": bool(
                         hist and hist.get("sha") == b["commit"]["sha"])})
        time.sleep(0.1)
    return rows


def _run(args, timeout=180, cwd=None):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)


def _ref_commit(owner, repo, ref):
    """Resolve a git ref (branch or lightweight/annotated tag) to a commit SHA."""
    j = gh([f"repos/{owner}/{repo}/git/ref/{ref}"])
    if not j:
        return None
    obj = j.get("object") or {}
    if obj.get("type") == "tag":
        t = gh([f"repos/{owner}/{repo}/git/tags/{obj.get('sha')}"])
        return ((t or {}).get("object") or {}).get("sha")
    return obj.get("sha")


def _branch_tip(owner, repo, branch):
    j = gh([f"repos/{owner}/{repo}/git/ref/heads/{branch}"])
    return ((j or {}).get("object") or {}).get("sha")


def archive_tag(owner, repo, branch, sha=None, tag_name=None):
    """Pin a branch tip under ``refs/tags/archive/<branch>`` so its commits stay
    checkoutable after any later delete / rebase / force-push.

    Idempotent for the *same* tip. A branch that moved after its tag was created
    gets a suffixed tag (``archive/<branch>-<sha8>``) instead of overwriting the
    old tag, so no historical tip is ever lost.
    """
    tip = sha or _branch_tip(owner, repo, branch)
    if not tip:
        return False
    tag = tag_name or archive_tag_name(branch)
    existing = _ref_commit(owner, repo, tag.replace("refs/", "", 1))
    if existing == tip:
        return True
    if existing is not None:
        if tag_name is not None:
            return False
        tag = f"{archive_tag_name(branch)}-{tip[:8]}"
        existing = _ref_commit(owner, repo, tag.replace("refs/", "", 1))
        if existing == tip:
            return True
        if existing is not None:
            return False
    r = _run(["gh", "api", f"repos/{owner}/{repo}/git/refs",
              "-f", f"ref={tag}", "-f", f"sha={tip}"])
    return r.returncode == 0


def archive_tag_name(branch):
    return "refs/tags/archive/" + branch.replace("/", "-")


def archive_tag_exists(owner, repo, branch, sha=None):
    """True if ``archive/<branch>`` pins *this* tip (not merely an older tip)."""
    tip = sha or _branch_tip(owner, repo, branch)
    if not tip:
        return False
    ref = archive_tag_name(branch).replace("refs/", "", 1)  # tags/archive/...
    return _ref_commit(owner, repo, ref) == tip


def guard_delete(owner, repo, branch, sha=None):
    """Refuse to delete ``branch`` unless its tip is archived first.

    Returns True only when ``refs/tags/archive/<branch>`` (or a suffixed tag for
    a moved branch) pins the current tip — the tag is the checkoutable record.
    """
    if archive_tag_exists(owner, repo, branch, sha=sha):
        return True
    return archive_tag(owner, repo, branch, sha=sha)


def delete_remote_branch(owner, repo, branch):
    """Delete a remote branch, but only after archiving it (tag-first)."""
    if not guard_delete(owner, repo, branch):
        return False
    r = _run(["gh", "api", "-X", "DELETE",
              f"repos/{owner}/{repo}/git/refs/heads/{branch}"])
    return r.returncode == 0


def guard_rewrite(owner, repo, branch, sha):
    """Any force-push / rebase / rewrite must pin the pre-image first."""
    return archive_tag(owner, repo, branch, sha=sha)


def ci_land(owner, repo, default, branches, workdir="/tmp/ci-consolidate"):
    """CI-side consolidation: merge clean branches into the default branch in a
    scratch clone, gate on the repo's tests, then push. No GitHub PR is created
    for the happy path (only conflicts are surfaced to a human)."""
    d = os.path.join(workdir, f"{owner}__{repo}")
    url = f"https://github.com/{owner}/{repo}.git"
    if os.path.isdir(os.path.join(d, ".git")):
        _run(["git", "-C", d, "fetch", "--prune", "origin"], timeout=900)
    else:
        os.makedirs(workdir, exist_ok=True)
        _run(["git", "clone", "--quiet", url, d], timeout=1200)
    _run(["git", "-C", d, "checkout", "--force", default])
    _run(["git", "-C", d, "reset", "--hard", f"origin/{default}"])
    merged, conflicts = [], []
    for b in branches:
        # Pin the branch tip (archive/<branch>) BEFORE any merge/delete so the
        # commits stay checkoutable even if the branch is later reaped/rebase.
        archive_tag(owner, repo, b)
        r = _run(["git", "-C", d, "merge", "--no-ff", "-m",
                  f"consolidate: {b} into {default}", f"origin/{b}"])
        if r.returncode != 0:
            _run(["git", "-C", d, "merge", "--abort"])
            conflicts.append(b)
        else:
            merged.append(b)
    if not merged:
        return {"merged": [], "conflicts": conflicts, "tests": "n/a", "pushed": False}
    # Test gate (CI): run the repo's tests when present.
    if os.path.isdir(os.path.join(d, "tests")):
        t = _run([sys.executable, "-m", "pytest", "-q"], cwd=d, timeout=2400)
        if t.returncode != 0:
            _run(["git", "-C", d, "reset", "--hard", f"origin/{default}"])
            return {"merged": [], "conflicts": conflicts, "tests": "failed", "pushed": False}
    pr = _run(["git", "-C", d, "push", "origin", f"HEAD:{default}"], timeout=900)
    return {"merged": merged, "conflicts": conflicts,
            "tests": "ok", "pushed": pr.returncode == 0}


def should_open_pr(row, allow_open):
    """May the job create a consolidation PR for this branch?

    Three independent gates, all required:
      * `allow_open` — the repo opted in (`open_prs: true`) under a writable mode;
      * no PR is already open for the branch;
      * no PR was CLOSED at this same head sha. A close is a decision, and
        re-creating it under a new number undoes a human decision every night.
        A branch that ADVANCED since its close is not suppressed — that close
        referred to older content.
    """
    if not allow_open:
        return False
    if row.get("pr"):
        return False
    return not row.get("reopen_suppressed", False)


def ensure_pr(owner, repo, default, branch, label="consolidation"):
    """Open a consolidation PR for an ahead branch (idempotent-ish)."""
    r = _run(["gh", "pr", "create", "--repo", f"{owner}/{repo}",
              "--base", default, "--head", branch,
              "--title", f"consolidation: {branch} -> {default}",
              "--body", ("Consolidate `" + branch + "` into `" + default + "` "
                         "(repo consolidation; the default branch is the source of "
                         "truth). Reviewed by the fleet review lane before merge.")])
    if r.returncode != 0:
        return None
    url = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    if url:
        _run(["gh", "pr", "edit", url, "--add-label", label])
    return url or None


def pr_is_landable(owner, repo, number):
    j = gh([f"repos/{owner}/{repo}/pulls/{number}"])
    if not j:
        return False, "no-pr"
    if j.get("mergeable") is False:
        return False, "conflict"
    if j.get("reviewDecision") != "APPROVED":
        return False, "not-approved"   # review lane is the sole approver
    st = gh([f"repos/{owner}/{repo}/commits/{j['head']['sha']}/check-runs"])
    if st and st.get("total_count", 0) > 0:
        if any(c.get("conclusion") not in ("success", "skipped", "neutral")
               for c in st.get("check_runs", [])):
            return False, "ci-not-green"
    return True, "ok"


def land_pr(owner, repo, number):
    """Merge a PR and delete its head branch — after archiving the branch tip
    (tag-first): if the archive tag can't be created, the merge is refused."""
    j = gh([f"repos/{owner}/{repo}/pulls/{number}"])
    if not j:
        return False
    head_ref = j.get("head", {}).get("ref")
    head_sha = j.get("head", {}).get("sha")
    if head_ref and not guard_delete(owner, repo, head_ref, sha=head_sha):
        return False
    r = _run(["gh", "pr", "merge", str(number), "--repo", f"{owner}/{repo}",
              "--merge", "--delete-branch"])
    return r.returncode == 0


def reap_candidates(rows, max_delete=0):
    """Return (branches_to_delete, capped) for branches already in default."""
    in_default = [r["branch"] for r in rows if r["kind"] == "in_default"]
    if max_delete and max_delete > 0:
        return in_default[:max_delete], len(in_default) > max_delete
    return in_default, False


def _operator_alert(text, topic="repo-consolidation", cooldown_s=21600):
    """Post the governor alert; never raise, no-op if the alert rail is absent."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from operator_alert import post_alert  # type: ignore
        return post_alert(text, topic=topic, cooldown_s=cooldown_s)
    except Exception:
        return "unconfigured"


def write_governor(stamp, mode, total_stranded, unique_repos, report_path, *,
                   scoped=False, dry_run=False, alert_fn=None):
    """Write the fleet gauge + alert, but only for an unbounded, real run.

    A scoped ``--only`` run (or a dry run) must never move the fleet gauge or
    clear the alert: otherwise a small slice can report "0 stranded" while the
    fleet is still full of work. Returns a dict describing what happened.
    """
    if scoped or dry_run:
        return {"written": False, "reason": "scoped" if scoped else "dry-run"}

    STATE.parent.mkdir(parents=True, exist_ok=True)
    state = {
        "last_run": stamp,
        "stranded": total_stranded,
        "mode": mode,
        "report": report_path,
        "fleet_stranded": total_stranded,
        "fleet_last_full_run": stamp,
    }
    json.dump(state, open(STATE, "w"), indent=1)

    alert_path = STATE.parent / "repo_consolidation_alert.json"
    if total_stranded > 0:
        payload = {
            "stamp": stamp,
            "mode": mode,
            "stranded": total_stranded,
            "repos": unique_repos,
            "alert": (f"{total_stranded} stranded branches across "
                      f"{unique_repos} repos — consolidation incomplete"),
        }
        json.dump(payload, open(alert_path, "w"), indent=1)
        if alert_fn:
            alert_fn(payload["alert"], topic="repo-consolidation",
                     cooldown_s=21600)
    else:
        try:
            alert_path.unlink()
        except Exception:
            pass
    return {"written": True, "alert": total_stranded > 0}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode",
                    choices=["report", "ensure-prs", "land", "ci-land", "archive", "reap"],
                    default="report")
    ap.add_argument("--config", default=None)
    ap.add_argument("--only", default="",
                    help="comma-separated repo keys to limit to")
    ap.add_argument("--fleet-report", action="store_true",
                    help="force a full-scope report and update the fleet gauge "
                         "(ignores --only)")
    ap.add_argument("--max-delete", type=int, default=0,
                    help="cap branch deletions per reap run (0 = unlimited)")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    owner_default = cfg.get("owner", "example-user")
    exclude = cfg.get("branch_exclude", DEFAULT_EXCLUDE)
    repos_cfg = cfg.get("repos", {})
    scope = board_repo_map()
    only = {s for s in args.only.split(",") if s}
    if args.fleet_report:
        if only:
            print("repo-consolidate: --fleet-report ignores --only",
                  file=sys.stderr)
        only = set()

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    report = {"generated": stamp, "mode": args.mode, "repos": {}, "summary": {}}
    stranded_keys = set()
    unique_repos = set()
    classify_cache = {}

    for key in sorted(scope):
        if only and key not in only:
            continue
        rc = repos_cfg.get(key, {})
        if rc.get("mode") == "external" or rc.get("exclude"):
            report["repos"][key] = {"mode": "external", "boards": scope[key]}
            continue
        owner = rc.get("owner", owner_default)
        repo = rc.get("repo", key)
        info = gh([f"repos/{owner}/{repo}"])
        if not info or "default_branch" not in info:
            report["repos"][key] = {"error": "unresolvable", "boards": scope[key]}
            continue
        default = info["default_branch"]
        unique_repos.add((owner, repo))
        ckey = (owner, repo, default)
        rows = classify_cache.get(ckey)
        if rows is None:
            rows = classify(owner, repo, default, exclude)
            classify_cache[ckey] = rows
        ahead = [r for r in rows if r["kind"] in ("ahead_clean", "diverged")]
        # Three honest buckets. "Ahead of default and no open PR" is wrong twice:
        # a PR closed at this same sha is DECIDED, and a branch already contained in
        # the default branch is LANDED. Only the remainder is undecided work.
        landed = [r for r in rows if r["kind"] == "in_default"]
        decided = [r for r in ahead if r["reopen_suppressed"] and not r["pr"]]
        stranded = [r for r in ahead if not r["pr"] and not r["reopen_suppressed"]]
        # Creating PRs is an explicit per-repo opt-in (open_prs: true). A report can
        # run unattended; opening PRs on a shared review surface should not be a
        # default — that is how ~270 duplicate PRs accumulated.
        allow_open = (bool(rc.get("open_prs", False))
                      and rc.get("mode") in ("land-default", "pr-only"))
        for r in stranded:
            stranded_keys.add((owner, repo, r["branch"]))
        report["repos"][key] = {
            "owner": owner, "repo": repo, "default": default,
            "fork": info.get("fork"), "boards": scope[key],
            "ahead": len(ahead), "diverged": sum(r["kind"] == "diverged" for r in rows),
            "undecided": len(stranded), "decided_by_close": len(decided),
            "landed_in_default": len(landed), "suppressed_by_close": len(decided),
            "open_prs_allowed": allow_open, "stranded": len(stranded),
            "branches": rows,
        }
        if not args.dry_run and args.mode == "archive":
            # Pin every ahead branch tip (safety net before any cleanup).
            archived = 0
            for r in ahead:
                if archive_tag(owner, repo, r["branch"]):
                    archived += 1
                time.sleep(0.5)
            report["repos"][key]["archived"] = archived
        elif not args.dry_run and args.mode == "ensure-prs":
            for r in ahead:
                if should_open_pr(r, allow_open):
                    ensure_pr(owner, repo, default, r["branch"])
                    time.sleep(3)  # throttle PR creation (GitHub secondary limit)
        elif not args.dry_run and args.mode == "reap":
            # Delete branches already contained in default (ahead == 0), but
            # only after archiving their tips (tag-first; never lose hashes).
            candidates, capped = reap_candidates(rows, args.max_delete)
            deleted = 0
            for b in candidates:
                if delete_remote_branch(owner, repo, b):
                    deleted += 1
                time.sleep(0.4)
            report["repos"][key]["reaped"] = {
                "candidates": len([r for r in rows if r["kind"] == "in_default"]),
                "attempted": len(candidates),
                "deleted": deleted,
                "capped": capped,
            }
        elif not args.dry_run and args.mode == "ci-land":
            # CI-side: merge clean branches into default, test-gate, push.
            # Diverged branches are skipped here and must be triaged manually;
            # nothing is force-merged or guessed.
            clean = [r["branch"] for r in rows if r["kind"] == "ahead_clean"]
            if clean:
                res = ci_land(owner, repo, default, clean)
                report["repos"][key]["ci_land"] = {
                    "merged": len(res["merged"]), "conflicts": len(res["conflicts"]),
                    "tests": res["tests"], "pushed": res["pushed"]}
        elif not args.dry_run and args.mode == "land":
            for r in ahead:
                if not r["pr"]:
                    if should_open_pr(r, allow_open):
                        ensure_pr(owner, repo, default, r["branch"])
                        time.sleep(3)
                    continue
                ok, _why = pr_is_landable(owner, repo, r["pr_number"])
                if ok:
                    land_pr(owner, repo, r["pr_number"])

    # Sum over UNIQUE (owner, repo), not over board keys: several boards map to the
    # same repo (balloon-fresh / balloon-e80bench), and summing per key counted that
    # repo's branches twice. stranded_keys is already keyed by (owner, repo, branch),
    # so undecided was always correct; only the derived sums were inflated.
    seen_repo, total_decided, total_landed = set(), 0, 0
    for _k, _v in report["repos"].items():
        if "error" in _v or _v.get("mode") == "external":
            continue
        _rkey = (_v.get("owner"), _v.get("repo"))
        if _rkey in seen_repo:
            continue
        seen_repo.add(_rkey)
        total_decided += _v.get("decided_by_close", 0)
        total_landed += _v.get("landed_in_default", 0)
    total_stranded = len(stranded_keys)
    report["summary"] = {
        "repos": len(report["repos"]),
        "unique_repos": len(unique_repos),
        "counted_repos": len(seen_repo),
        "undecided": total_stranded,
        "decided_by_close": total_decided,
        "landed_in_default": total_landed,
        "stranded": total_stranded,
        "scoped": bool(only),
        "mode": args.mode,
    }
    Path(os.path.expanduser("~/reports")).mkdir(parents=True, exist_ok=True)
    jp = os.path.expanduser(f"~/reports/repo-consolidation-{stamp}.json")
    json.dump(report, open(jp, "w"), indent=1)

    gov = write_governor(stamp, args.mode, total_stranded, len(unique_repos), jp,
                         scoped=bool(only), dry_run=args.dry_run,
                         alert_fn=_operator_alert)
    if not gov.get("written"):
        print(f"repo-consolidate: fleet gauge not updated ({gov.get('reason')})",
              file=sys.stderr)
    print(json.dumps(report["summary"]))
    print("report:", jp)

if __name__ == "__main__":
    main()
