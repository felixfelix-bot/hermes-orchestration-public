#!/usr/bin/env python3
"""ci_coverage_probe.py — does ngit CI coverage exist for the repos whose cards
are blocked on `ci_evidence`?

`ci_evidence` is missing on essentially every blocked completion card. One proof
of "no results" for one commit is not a pattern: a card's *head* can lack a
result while the repo has coverage, or the repo may have no ngit-CI watch at all
— in which case `ci_evidence` is structurally unsatisfiable and the right fix is
ONE policy decision (exempt it where no coverage exists), not N waivers.

READ-ONLY against the boards; one `ngit_ci_evidence` call per distinct repo.
Classifies each repo as coverage / no-coverage / probe-error and emits an
artifact + summary.

Usage:
  ci_coverage_probe.py [--board B ...] [--limit-repos N] [--timeout S]
                       [--ngit-tool PATH] [--artifact PATH] [--json]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gate_engine as ge  # type: ignore

REPO = HERE.parents[1]
RE_CIEV = re.compile(r"ci_evidence\s+repo=([^\s]+)\s+head=([0-9a-fA-F]+)")
DEFAULT_NGIT = Path(os.path.expanduser("~/.hermes/bot/governance/ngit_ci_evidence.py"))


def _boards(slugs):
    if slugs:
        return [ge.BOARDS / s for s in slugs]
    return sorted(p.parent for p in ge.BOARDS.glob("*/kanban.db"))


def _has_table(conn, name):
    try:
        return conn.execute("select 1 from sqlite_master where type='table' and name=?",
                            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def collect_repos(slugs):
    """repo -> {"count": n, "heads": [...]} over blocked completion-shaped cards."""
    out: dict[str, dict] = {}
    for bdir in _boards(slugs):
        db = bdir / "kanban.db"
        if not db.exists():
            continue
        conn = sqlite3.connect(str(db))
        try:
            if not _has_table(conn, "tasks"):
                continue
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)")}
            where = "status='blocked'"
            if "block_kind" in cols:
                where += " and (coalesce(block_kind,'')='completion'"
                if "completed_at" in cols:
                    where += " or completed_at is not null"
                where += ")"
            elif "completed_at" in cols:
                where += " and completed_at is not null"
            try:
                rows = conn.execute(f"select id, coalesce(result,'') from tasks "
                                    f"where {where}").fetchall()
            except sqlite3.Error:
                continue
            for tid, result in rows:
                text = ge.evidence_text(conn, tid, result)
                for repo, head in RE_CIEV.findall(text):
                    e = out.setdefault(repo, {"count": 0, "heads": []})
                    e["count"] += 1
                    if head not in e["heads"] and len(e["heads"]) < 5:
                        e["heads"].append(head)
        finally:
            conn.close()
    return out


def probe_repo(repo, ngit_tool, timeout):
    """(status, detail): status in {coverage, no-coverage, error}."""
    tool = Path(os.path.expanduser(str(ngit_tool)))
    if not tool.exists():
        return "error", f"ngit tool not found: {tool}"
    try:
        r = subprocess.run([sys.executable, str(tool), repo, "--json",
                            "--timeout", str(timeout)],
                           capture_output=True, text=True, timeout=timeout + 30)
    except subprocess.TimeoutExpired:
        return "error", "timeout"
    # Exit codes: 0 all success | 1 any non-success | 2 no results |
    # 3 nak missing | 4 no results (--require-conclusion) | 5 tooling error.
    # A rc of 0 OR 1 means results EXIST (rc=1 = at least one red) -> the repo
    # has CI coverage; only rc 2/4 mean "no results at all".
    if r.returncode in (0, 1) and r.stdout.strip():
        try:
            n = len(json.loads(r.stdout))
        except ValueError:
            n = 0
        flag = "green" if r.returncode == 0 else "has-red"
        return "coverage", f"{n} result(s) [{flag}]"
    if r.returncode in (2, 4):
        return "no-coverage", "no kind-9842 results"
    if r.returncode == 3:
        return "error", "nak missing"
    return "error", f"rc={r.returncode}: {(r.stderr or '').strip()[:120]}"


def probe(slugs, ngit_tool, timeout, limit_repos, probe_fn=None):
    repos = collect_repos(slugs)
    probe_fn = probe_fn or (lambda r: probe_repo(r, ngit_tool, timeout))
    rows = []
    for repo, meta in sorted(repos.items(), key=lambda kv: -kv[1]["count"]):
        if len(rows) >= limit_repos:
            break
        status, detail = probe_fn(repo)
        rows.append({"repo": repo, "cards": meta["count"],
                     "heads": meta["heads"], "status": status, "detail": detail})
    summary = {"coverage": 0, "no-coverage": 0, "error": 0}
    for r in rows:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    return {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(
                timespec="seconds"),
            "repos": len(rows), "summary": summary, "rows": rows}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--limit-repos", type=int, default=40)
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--ngit-tool", default=str(DEFAULT_NGIT))
    ap.add_argument("--artifact")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = probe(args.boards, args.ngit_tool, args.timeout, args.limit_repos)
    if args.json:
        print(json.dumps(res, indent=1))
    else:
        print(f"[ci-coverage] repos={res['repos']} {res['summary']}")
        for r in res["rows"]:
            if r["status"] != "coverage":
                print(f"  {r['status']:12s} {r['repo']} (cards={r['cards']}) "
                      f"{r['detail']}")
    art = (Path(args.artifact) if args.artifact else
           REPO / "state" / "reports" /
           f"ci-coverage-{_dt.date.today().isoformat()}.json")
    try:
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_text(json.dumps(res, indent=1))
        print(f"[ci-coverage] wrote {art}")
    except OSError as e:
        print(f"[ci-coverage] artifact write skipped: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
