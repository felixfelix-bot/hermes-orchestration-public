#!/usr/bin/env python3
"""cron_script_guard.py — no_agent watchdog: an ENABLED cron job that names a
script the scheduler can never resolve.

Why this exists (card t_a8401ded, 2026-09-23)
---------------------------------------------
`cron/scheduler.py` resolves a relative ``script:`` under
``_get_hermes_home()/scripts`` — the scripts dir of the Hermes home that owns the
job: ``$HERMES_HOME`` when the gateway sets it (the default-profile gateway unit
here runs with ``HERMES_HOME=~/.hermes``), else ``~/.hermes``. It REFUSES any
absolute path that escapes that directory ("path traversal guard"). Two ansible
roles installed their scripts only into ``~/.hermes/profiles/manager/scripts``
while the jobs ran from the default home, so ENABLED jobs failed on every tick
with ``Script not found: ...``. Because those jobs are ``deliver=local``, the
scheduler wrote the failure into ``cron/output/<id>/<ts>.md`` and pushed it
nowhere; the only alert cron read a different job's output, so the defect hid for
days at a 15-minute cadence.

Card t_d2138f4f (2026-09-25): the guard itself was pointed at a hard-coded
``~/.hermes/profiles/manager`` home. On a host whose cron home is the *default*
home that store does not exist, so the guard printed nothing while three ENABLED
jobs (unified-system-alert, home-integrity, proxy-watchdog) failed every tick.
The guard now audits the store of the home whose scheduler ran it — the same
resolution the scheduler uses to find the script — so it cannot drift from the
thing it audits.

Contract
--------
* Empty stdout == healthy (the no_agent silent contract). Nothing is printed
  when every enabled job's script resolves.
* Every finding is human-readable, multi-line, and printed for ``deliver=origin``
  cron delivery. Static resolution is the primary signal (deterministic, no
  output-file heuristics); the newest cron output is read only to add the
  captured failure line as evidence.
* Always exit 0: a non-zero exit is itself delivered verbatim as a cron failure.

Env overrides (tests): CRON_GUARD_JOBS, CRON_GUARD_SCRIPTS_DIR,
CRON_GUARD_OUTPUT_DIR, CRON_GUARD_CHATTER_RUNS.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

HOME = Path(os.path.expanduser("~"))


def hermes_home() -> Path:
    """The home whose scheduler runs this guard — the same resolution the
    scheduler uses for ``script:`` paths.

    ``cron/scheduler.py`` -> ``_get_hermes_home()/scripts``; ``_get_hermes_home()``
    honours ``HERMES_HOME`` (set by the gateway unit / by ``ensure_cron.py``) and
    falls back to ``~/.hermes``. Hard-coding the manager PROFILE dir here made the
    guard read a store that does not exist on a default-home host: silence while
    three ENABLED jobs failed every tick (card t_d2138f4f).
    """
    env = (os.environ.get("HERMES_HOME") or "").strip()
    return Path(env).expanduser() if env else HOME / ".hermes"


HOME_DIR = hermes_home()

JOBS = Path(os.environ.get("CRON_GUARD_JOBS") or HOME_DIR / "cron" / "jobs.json")
SCRIPTS_DIR = Path(os.environ.get("CRON_GUARD_SCRIPTS_DIR") or HOME_DIR / "scripts")
OUTPUT_DIR = Path(os.environ.get("CRON_GUARD_OUTPUT_DIR") or HOME_DIR / "cron" / "output")
CHATTER_RUNS = int(os.environ.get("CRON_GUARD_CHATTER_RUNS") or "3")


def load_jobs(path) -> list:
    """jobs.json as a list, tolerating dict-wrapped or dict-keyed shapes."""
    try:
        data = json.loads(Path(path).read_text())
    except Exception:
        return []
    jobs = data if isinstance(data, list) else data.get("jobs", [])
    if isinstance(jobs, dict):
        jobs = list(jobs.values())
    return jobs or []


def resolve(script: str, scripts_dir) -> Path:
    """Mirror scheduler resolution: expanduser, relative => <scripts_dir>/name."""
    p = Path(script).expanduser()
    return p if p.is_absolute() else Path(scripts_dir) / p


def escape_report(script: str, scripts_dir) -> str | None:
    """The scheduler's traversal guard, restated: an absolute script that is not
    inside scripts_dir is blocked before the existence check."""
    p = Path(script).expanduser()
    if not p.is_absolute():
        return None
    base = Path(scripts_dir).resolve()
    try:
        p.resolve().relative_to(base)
    except ValueError:
        return f"outside the scheduler's scripts dir ({base})"
    return None


def newest_output(output_dir, job_id: str):
    d = Path(output_dir) / str(job_id)
    if not d.is_dir():
        return None, ""
    files = sorted((f for f in d.glob("*.md") if f.is_file()),
                   key=lambda f: f.stat().st_mtime, reverse=True)
    if not files:
        return None, ""
    try:
        return files[0], files[0].read_text(errors="replace")
    except OSError:
        return files[0], ""


def _payload(text: str) -> str | None:
    """Extract delivered payload; silent runs are a hard streak boundary."""
    if "**Status:** silent (empty output)" in text:
        return None
    return text.split("\n---\n", 1)[1] if "\n---\n" in text else text


def chatty_findings(jobs, output_dir=OUTPUT_DIR, k=CHATTER_RUNS) -> list:
    out = []
    for job in jobs:
        if not (job.get("enabled") and job.get("no_agent") and
                str(job.get("deliver", "")).lower() in {"origin", "all", "signal", "signal-group"}):
            continue
        files = sorted((f for f in (Path(output_dir) / str(job.get("id", "?"))).glob("*.md") if f.is_file()),
                       key=lambda f: f.stat().st_mtime)
        streak = []
        for path in files:
            try: text = path.read_text(errors="replace")
            except OSError: continue
            payload = _payload(text)
            if payload is None:
                streak = []
            else:
                streak.append(payload)
                if len(streak) > k: streak.pop(0)
        if len(streak) == k and len(set(streak)) == 1:
            out.append({"kind": "chatty no-op cron", "job": job.get("name") or job.get("id", "?"),
                        "id": job.get("id", "?"), "schedule": (job.get("schedule") or {}).get("display"),
                        "runs": k})
    return out


def failure_evidence(text: str) -> str:
    """The captured scheduler failure line, if the newest output carries one."""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(("Script not found:", "Blocked:")):
            return s
    if "**Status:** script failed" in text:
        return "**Status:** script failed"
    return ""


# Match a repo reference in path or quoted form:
#   $HOME/repos/foo        Path.home()/"repos"/"foo"      "repos": ["foo"]
# The name may not end in '.', and must be followed by a real separator — so prose
# like "the repos/ checkout." cannot invent a dependency (false positive 2026-10-13).
REPO_REF_RE = re.compile(
    r'repos["\']?\s*/\s*["\']?([A-Za-z0-9_-][A-Za-z0-9_.-]{2,}[A-Za-z0-9_-])'
    r'(?=[/"\'\s,)\]]|$)')

# Where repos may live on a fleet node: $HOME/repos (the loop layout) and an
# optional shared repo dir (the node-f canonical layout is /data/repos). The
# shared dir is overridable so the guard is testable and portable to hosts
# that keep every repo under $HOME.
ALT_REPO_DIR = Path(os.environ.get("CRON_GUARD_ALT_REPO_DIR") or "/data/repos")


def repo_dependency_findings(jobs, scripts_dir=SCRIPTS_DIR, home=None) -> list:
    """Enabled jobs whose script RESOLVES but reads a repo that is not on this node.

    Fleet-migration regression (2026-10-13): repos moved between hosts whose home
    dirs differ (node-a /home/fleet, node-f /home/fleet). ``work-and-apartment``
    was never migrated, so ``work_and_apartment_open_items.py`` resolved fine,
    exited 0..1 with ``data file missing /home/fleet/repos/work-and-apartment/
    data/open-items.json`` and (deliver=origin) surfaced a confusing alarm to the
    operator every night. The script was never the problem — the repo was absent.
    """
    home = Path(home) if home is not None else HOME
    out = []
    for j in jobs:
        if not j.get("enabled") or not j.get("script"):
            continue
        path = resolve(str(j["script"]), scripts_dir)
        if not path.is_file():
            continue  # already reported by the missing-script path
        try:
            body = path.read_text(errors="replace")
        except Exception:
            continue
        if "repos" not in body:
            continue
        refs = {m for m in REPO_REF_RE.findall(body)}
        refs = {r for r in refs if len(r) > 2 and not r.startswith((".", "$", "{"))}
        missing = sorted(r for r in refs if not _repo_present(r, home))
        if not missing:
            continue
        job_id = j.get("id", "?")
        out.append({
            "job": j.get("name") or job_id, "id": job_id, "script": j["script"],
            "kind": "cron-repo-dependency",
            "problem": f"repo(s) not on this node: {', '.join(missing)} "
                       f"(looked in $HOME/{'repos'}, {ALT_REPO_DIR})",
            "deliver": j.get("deliver"),
            "schedule": (j.get("schedule") or {}).get("display"),
            "evidence_file": None, "evidence": "",
        })
    return out


def _repo_present(name: str, home: Path) -> bool:
    """A repo counts as present if it exists in any of the fleet's repo layouts."""
    for base in (home / "repos", ALT_REPO_DIR):
        if (base / name).exists():
            return True
    return (home / name).exists()


def findings(jobs, scripts_dir=SCRIPTS_DIR, output_dir=OUTPUT_DIR, home=None) -> list:
    out = []
    for j in jobs:
        if not j.get("enabled"):
            continue
        script = j.get("script")
        if not script:
            continue  # LLM/prompt jobs have no script to resolve
        path = resolve(script, scripts_dir)
        escaped = escape_report(script, scripts_dir)
        problem = None
        if escaped:
            problem = f"script {script!r} resolves {escaped}"
        elif not path.exists():
            problem = f"script missing: {path}"
        elif not path.is_file():
            problem = f"script path is not a file: {path}"
        if not problem:
            continue
        job_id = j.get("id", "?")
        name = j.get("name") or job_id
        ofile, otext = newest_output(output_dir, job_id)
        ev = failure_evidence(otext)
        out.append({
            "job": name, "id": job_id, "script": script, "problem": problem,
            "deliver": j.get("deliver"), "schedule": (j.get("schedule") or {}).get("display"),
            "evidence_file": None if ofile is None else str(ofile),
            "evidence": ev,
        })
    return out + repo_dependency_findings(jobs, scripts_dir, home) \
        + chatty_findings(jobs, output_dir)


def render(items: list) -> str:
    if not items:
        return ""
    chatty = [x for x in items if x.get("kind") == "chatty no-op cron"]
    repo_dep = [x for x in items if x.get("kind") == "cron-repo-dependency"]
    missing = [x for x in items if x.get("kind") not in ("chatty no-op cron",
                                                         "cron-repo-dependency")]
    lines = []
    for it in chatty:
        lines.append(f"chatty no-op cron: '{it['job']}' ({it['schedule']}) delivered an identical payload on its last {it['runs']} runs — a no_agent job delivers stdout verbatim; make it silent when idle or lower its cadence.")
    if repo_dep:
        lines.append(f"⚠️ CRON-REPO: {len(repo_dep)} enabled cron job(s) run a script whose "
                     "repo dependency is missing on this node — the job fails with a "
                     "confusing 'data file missing' and (deliver=origin) alarms the operator")
        for it in repo_dep:
            lines.append(f"  • {it['job']} ({it['id']}, {it['schedule']}, deliver={it['deliver']})")
            lines.append(f"    {it['problem']}")
        lines.append("  fix: migrate the repo to this node (rsync from the source host, then"
                     " symlink into $HOME/repos), or pause the job.")
    if not missing:
        return "\n".join(lines)
    lines.append(f"⚠️ CRON-SCRIPT: {len(missing)} enabled cron job(s) cannot run their script"
                 " — every tick fails silently when deliver=local")
    for it in missing:
        lines.append(f"  • {it['job']} ({it['id']}, {it['schedule']}, deliver={it['deliver']})")
        lines.append(f"    {it['problem']}")
        if it["evidence"]:
            lines.append(f"    last run captured: {it['evidence']}")
            lines.append(f"    ({it['evidence_file']})")
    lines.append("  fix: install the script into the scripts dir of the home that owns"
                 " the job (<home>/scripts, home = $HERMES_HOME or ~/.hermes),"
                 " or pause the job.")
    return "\n".join(lines)


def main() -> int:
    items = findings(load_jobs(JOBS))
    text = render(items)
    if text:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
