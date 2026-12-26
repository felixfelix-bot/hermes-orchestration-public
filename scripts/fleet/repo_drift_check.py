#!/usr/bin/env python3
"""repo_drift_check.py — live-vs-repo drift auditor (Phase L / L2).

Compares live managed files against the canonical base (`origin/master`) using
the Phase L manifest, and reports drift. authority=repo files MUST match the
base (role-deployed; drift is a clobber/revert hazard). authority=live files are
authored on the node and are never treated as failures.

Exit code: non-zero when any authority=repo file DRIFTED (unless --no-fail).

Usage:
  repo_drift_check.py [--repo DIR] [--root DIR] [--base-ref origin/master]
                      [--worktree DIR] [--manifest PATH] [--include-live]
                      [--no-fail] [--json] [--ledger PATH] [--state PATH]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import managed_manifest as mm  # noqa: E402

IN_SYNC = "IN_SYNC"
DRIFTED_LIVE_NEWER = "DRIFTED_LIVE_NEWER"
DRIFTED_REPO_NEWER = "DRIFTED_REPO_NEWER"
MISSING_LIVE = "MISSING_LIVE"
MISSING_REPO = "MISSING_REPO"
# A live file edited after the last repo commit is an unmanaged clobber (block).
# A repo change not yet deployed is expected ("roles deploy"); warn, don't block.
FAIL_STATES = {DRIFTED_LIVE_NEWER}

# Runtime checkout states (git working trees that must be clean/on-ref).
RUNTIME_CLEAN = "RUNTIME_CLEAN"
RUNTIME_DIRTY = "RUNTIME_DIRTY"
RUNTIME_OFF_REF = "RUNTIME_OFF_REF"
RUNTIME_MISSING = "RUNTIME_MISSING"
RUNTIME_BLOCK_STATES = {RUNTIME_DIRTY, RUNTIME_OFF_REF}

# Live managed directory roots (authority=repo). A deploy target that is itself
# a git checkout is a dual-authority hazard (2026-10-07): commits there are
# invisible to Ansible and the next converge reverts them.
LIVE_DIR_CLEAN = "LIVE_DIR_CLEAN"
LIVE_DIR_IS_GIT = "LIVE_DIR_IS_GIT"
LIVE_DIR_MISSING = "LIVE_DIR_MISSING"
LIVE_DIR_BLOCK_STATES = {LIVE_DIR_IS_GIT}


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", repo, *args],
                          capture_output=True, text=True)


def repo_commit_epoch(repo: str, base_ref: str, path: str) -> int | None:
    r = _git(repo, "log", "-1", "--format=%ct", base_ref, "--", path)
    try:
        return int(r.stdout.strip())
    except (ValueError, AttributeError):
        return None


def base_reader(repo: str, base_ref: str, worktree: str | None):
    """Return fn(repo_path)->bytes|None reading the canonical base content."""
    if worktree:
        wt = Path(worktree)
        head = _git(str(wt), "rev-parse", "HEAD")
        base = _git(repo, "rev-parse", base_ref)
        if head.returncode == 0 and base.returncode == 0 \
                and head.stdout.strip() == base.stdout.strip():
            def _read(p: str) -> bytes | None:
                f = wt / p
                return f.read_bytes() if f.is_file() else None
            return _read

    def _read_git(p: str) -> bytes | None:
        r = subprocess.run(["git", "-C", repo, "show", f"{base_ref}:{p}"],
                           capture_output=True)
        return r.stdout if r.returncode == 0 else None
    return _read_git


def _repo_commit_label(repo: str, base_ref: str, path: str) -> str | None:
    """`<short-sha> <subject>` of the newest commit touching ``path``."""
    r = _git(repo, "log", "-1", "--format=%h %s", base_ref, "--", path)
    label = r.stdout.strip() if r.returncode == 0 else ""
    return label or None


def audit(entries, read_base, repo: str | None = None,
          base_ref: str | None = None, include_live: bool = False,
          rule_meta: dict | None = None) -> list[dict]:
    rows: list[dict] = []
    for mf in entries:
        if mf.authority != "repo" and not include_live:
            continue
        live = Path(os.path.expanduser(mf.live_path))
        row = {"repo_path": mf.repo_path, "live_path": str(live),
               "authority": mf.authority, "rule_id": mf.rule_id}
        if not live.is_file():
            row["state"] = MISSING_LIVE
            rows.append(row)
            continue
        base = read_base(mf.repo_path)
        if base is None:
            row["state"] = MISSING_REPO
            rows.append(row)
            continue
        live_b = live.read_bytes()
        if _sha(base) == _sha(live_b):
            row["state"] = IN_SYNC
            rows.append(row)
            continue
        row["state"] = DRIFTED_LIVE_NEWER
        if repo and base_ref:
            ct = repo_commit_epoch(repo, base_ref, mf.repo_path)
            if ct is not None and int(live.stat().st_mtime) <= ct:
                row["state"] = DRIFTED_REPO_NEWER
        # Root-cause attribution (Phase 4b): name who owns the file and, for
        # repo-newer drift, the commit that moved it, so the reconciler knows
        # whether to deploy (repo intent) or commit back (live edit).
        meta = (rule_meta or {}).get(mf.rule_id) or {}
        if meta.get("owner_role"):
            row["owner_role"] = meta["owner_role"]
        if row["state"] == DRIFTED_LIVE_NEWER and meta.get("note"):
            row["live_writer_note"] = meta["note"]
        if row["state"] == DRIFTED_REPO_NEWER and repo and base_ref:
            row["repo_commit"] = _repo_commit_label(repo, base_ref, mf.repo_path)
        row["base_sha"] = _sha(base)[:12]
        row["live_sha"] = _sha(live_b)[:12]
        row["live_bytes"] = len(live_b)
        row["base_bytes"] = len(base)
        rows.append(row)
    return rows


def _attribution(row: dict) -> str:
    """One-line root-cause hint appended to drift rows in the text report."""
    bits = []
    if row.get("owner_role"):
        bits.append(f"owner={row['owner_role']}")
    if row.get("repo_commit"):
        bits.append(f"commit={row['repo_commit']}")
    return ("  [" + "; ".join(bits) + "]") if bits else ""


def summarise(rows: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    return counts


# Reconcile actions (card t_a7b71cae). The state alone is ambiguous: the same
# DRIFTED_REPO_NEWER means "a converge will deploy this" for an authority=repo
# file and "the live->repo mirror is ahead of live" for an authority=live one.
# docs/REPORT-live-vs-repo-drift-2026-10-08.md counted 69 DRIFTED_REPO_NEWER
# without that split, so it could not say which of them `make ansible` actually
# reconciles. Authority x direction is the action.
ACTION_DEPLOY = "deploy"            # authority=repo, repo newer -> converge installs
ACTION_INSTALL = "install"          # authority=repo, missing live -> repo->live dir
ACTION_COMMIT_BACK = "commit_back"  # authority=live, live newer -> belongs in repo
ACTION_MANUAL = "manual"            # authority=repo, live newer -> unmanaged edit
ACTION_LIVE_STALE = "live_stale"    # authority=live, repo newer -> mirror ahead only

RECONCILE_ACTIONS = (ACTION_DEPLOY, ACTION_INSTALL, ACTION_COMMIT_BACK,
                     ACTION_MANUAL, ACTION_LIVE_STALE)

# (authority, state) -> action. TOTAL over every pair except IN_SYNC (a no-op by
# definition), so the auditor can never report a row that the plan drops without
# saying so (review finding F1, gpt-6-astra PR #812: the first cut omitted
# ("repo", MISSING_LIVE) and lost 174 rows).
_ACTION_MAP = {
    # repo-owned: the recoverable direction is repo -> live
    ("repo", DRIFTED_REPO_NEWER): ACTION_DEPLOY,
    ("repo", MISSING_LIVE): ACTION_INSTALL,
    # live-owned: the recoverable direction is live -> repo, or nothing at all
    ("live", DRIFTED_LIVE_NEWER): ACTION_COMMIT_BACK,
    ("live", MISSING_REPO): ACTION_COMMIT_BACK,
    ("live", DRIFTED_REPO_NEWER): ACTION_LIVE_STALE,
    ("live", MISSING_LIVE): ACTION_LIVE_STALE,
    # repo-owned with live content the repo does not agree with: never silent
    ("repo", DRIFTED_LIVE_NEWER): ACTION_MANUAL,
    ("repo", MISSING_REPO): ACTION_MANUAL,
}


def reconcile_plan(rows: list[dict]) -> dict:
    """Bucket audit rows into reconcile actions.

    Every state except IN_SYNC maps to an action for both authorities, so the
    plan accounts for the whole audit. Authority is decisive for DIRECTION: an
    authority=live path is never deployed from the repo (the repo follows live),
    and an authority=repo path is never reverted or deleted silently — a live
    edit there is a blocking unmanaged edit reported under ``manual``.

    ``plan["unmapped"]`` carries any non-IN_SYNC row that fell through the map
    (an unknown authority, or a state added to the auditor without adding an
    action). It is empty by construction; the tests pin it empty so a future
    state cannot be dropped silently.
    """
    plan: dict = {a: [] for a in RECONCILE_ACTIONS}
    unmapped: list = []
    for r in rows:
        state = r.get("state")
        if state == IN_SYNC:
            continue
        action = _ACTION_MAP.get((r.get("authority"), state))
        if action:
            plan[action].append(r)
        else:
            unmapped.append(r)
    plan["unmapped"] = unmapped
    plan["counts"] = {a: len(plan[a]) for a in RECONCILE_ACTIONS}
    return plan


# --------------------------------------------------- auto-converge (Phase 2)
# Deploy-only drift is self-healing: an authority=repo file that is newer in the
# repo (or absent live) is exactly what a converge installs. Anything else is NOT
# safe to converge blindly — an unmanaged live edit (ACTION_MANUAL) would be lost
# if we converged over it, and an unmapped state is a bug. So auto-converge is
# opt-in, refuses on the unsafe classes, and enqueues at most one request.
AUTO_CONVERGE_ACTIONS = (ACTION_DEPLOY, ACTION_INSTALL)


def auto_converge_decision(plan: dict, blockers: int = 0) -> tuple[str, str]:
    """Classify whether the plan may be auto-converged.

    Returns ``(status, reason)`` where status is ``converge`` / ``refuse`` /
    ``noop``. ``blockers`` counts runtime/live-dir failures that a converge
    cannot fix.
    """
    if plan.get("unmapped"):
        return "refuse", f"{len(plan['unmapped'])} unmapped audit row(s)"
    if blockers:
        return "refuse", f"{blockers} runtime/live-dir blocker(s)"
    manual = plan.get(ACTION_MANUAL) or []
    if manual:
        return "refuse", f"{len(manual)} manual/unmanaged live edit(s)"
    n = sum(len(plan.get(a) or []) for a in AUTO_CONVERGE_ACTIONS)
    if n == 0:
        return "noop", "no deployable drift"
    return "converge", f"{n} deployable path(s)"


def _converge_signature(plan: dict, playbook: str) -> str:
    paths = sorted(r["repo_path"] for a in AUTO_CONVERGE_ACTIONS
                   for r in plan.get(a) or [])
    return hashlib.sha256((playbook + "\n" + "\n".join(paths)).encode()).hexdigest()


def _within_ttl(stamp: Path, sig: str, ttl_s: int, now: float) -> bool:
    try:
        data = json.loads(stamp.read_text())
        return data.get("sig") == sig and (now - float(data.get("ts", 0))) < ttl_s
    except (OSError, ValueError, TypeError):
        return False


def _write_stamp(stamp: Path, sig: str, now: float) -> None:
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.write_text(json.dumps({"sig": sig, "ts": now}))
    except OSError:
        pass


def _request_converge(cmd: str, playbook: str) -> tuple[int, str]:
    """Enqueue one converge request; returns (rc, output). Never raises."""
    try:
        p = subprocess.run([cmd, playbook], capture_output=True, text=True,
                           timeout=60)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def _alert(text: str) -> None:
    """Best-effort operator alert; missing relay config is a no-op."""
    try:
        sys.path.insert(0, str(Path.home() / ".hermes" / "scripts"))
        from operator_alert import post_alert  # type: ignore
        post_alert(text, topic="repo-drift-converge", cooldown_s=21600)
    except Exception:
        pass


def run_auto_converge(plan: dict, *, playbook: str, cmd: str, stamp: Path,
                      ttl_s: int, blockers: int = 0,
                      now: float | None = None) -> tuple[str, str, bool]:
    """Apply the auto-converge decision. Returns (status, detail, enqueued).

    status: ``converge`` (queued now), ``skip`` (same plan already requested
    within ``ttl_s``), ``noop``, ``refuse``, or ``error`` (enqueue failed).
    """
    status, reason = auto_converge_decision(plan, blockers)
    if status != "converge":
        return status, reason, False
    sig = _converge_signature(plan, playbook)
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    if _within_ttl(stamp, sig, ttl_s, now):
        return "skip", f"already requested ({sig[:12]})", False
    rc, out = _request_converge(cmd, playbook)
    if rc != 0:
        return "error", out.strip()[:300], False
    _write_stamp(stamp, sig, now)
    return "converge", reason, True


def _resolve_quarantine_dir(quarantine_dir: str) -> Path:
    """Return a writable quarantine dir, tolerating a dangling symlink.

    2026-10-07: ``~/.hermes/quarantine`` is a symlink to an sshfs offload mount
    (``/mnt/node-b-lexar/...``). When that mount is down the symlink dangles and
    ``mkdir(exist_ok=True)`` raises ``FileExistsError`` (``exists()`` follows the
    symlink, so ``exist_ok`` does not suppress), crashing the deploy gate. Fall
    back to a sibling ``<name>-local`` directory instead.
    """
    qdir = Path(os.path.expanduser(quarantine_dir))
    if qdir.is_symlink() and not qdir.exists():
        qdir = qdir.parent / f"{qdir.name}-local"
    try:
        qdir.mkdir(parents=True, exist_ok=True)
    except OSError:
        qdir = qdir.parent / f"{qdir.name}-local"
        qdir.mkdir(parents=True, exist_ok=True)
    return qdir


def _quarantine(checkout: dict, quarantine_dir: str) -> dict:
    """Preserve a dirty runtime checkout without mutating it.

    Writes a binary patch of tracked changes, a tar of untracked files, and a
    backup branch (created via ``git stash create`` + ``update-ref`` so the
    working tree is never touched).
    """
    path = Path(os.path.expanduser(checkout["path"]))
    cid = checkout.get("id", "checkout")
    qdir = _resolve_quarantine_dir(quarantine_dir)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    art: dict = {"ts": ts, "quarantine_dir": str(qdir)}

    diff = subprocess.run(["git", "-C", str(path), "diff", "--binary", "HEAD"],
                          capture_output=True)
    if diff.returncode == 0 and diff.stdout:
        patch = qdir / f"{cid}-{ts}.patch"
        patch.write_bytes(diff.stdout)
        art["patch"] = str(patch)

    unt = subprocess.run(["git", "-C", str(path), "ls-files", "--others",
                          "--exclude-standard"], capture_output=True, text=True)
    untracked = [ln for ln in unt.stdout.splitlines() if ln.strip()]
    if untracked:
        tar = qdir / f"{cid}-{ts}-untracked.tar.gz"
        subprocess.run(["tar", "-czf", str(tar), "-C", str(path), *untracked],
                       capture_output=True)
        art["untracked_tar"] = str(tar)

    stash = subprocess.run(["git", "-C", str(path), "stash", "create"],
                           capture_output=True, text=True)
    sha = stash.stdout.strip()
    if sha:
        branch = f"backup/{socket.gethostname()}/dirty-{ts}"
        subprocess.run(["git", "-C", str(path), "update-ref",
                        f"refs/heads/{branch}", sha], capture_output=True)
        art["backup_branch"] = branch
    return art


def check_runtime_checkouts(checkouts: list[dict], quarantine: bool = False,
                            quarantine_dir: str | None = None) -> list[dict]:
    """Audit runtime git checkouts: clean tree + on the authoritative ref."""
    rows: list[dict] = []
    for rc in checkouts:
        path = Path(os.path.expanduser(rc.get("path", "")))
        row = {"id": rc.get("id"), "runtime_path": str(path),
               "blocking": bool(rc.get("blocking", True))}
        if not (path / ".git").exists():
            row["state"] = RUNTIME_MISSING
            rows.append(row)
            continue
        head = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
        row["head"] = head[:12]
        # --ignore-submodules=dirty: nested-repo (gitlink) *working-tree* dirt
        # cannot be landed in this repo — e.g. kanban task workspaces under
        # state/kanban/boards/*/t_*. Without this, a primary mirror containing
        # embedded task repos looks permanently dirty and deploy.sh refuses
        # forever. A gitlink whose recorded commit differs from the checkout is
        # still reported (that IS primary drift).
        dirty = subprocess.run(
            ["git", "-C", str(path), "status", "--porcelain",
             "--ignore-submodules=dirty"],
            capture_output=True, text=True).stdout
        changed = [ln for ln in dirty.splitlines() if ln.strip()]
        ref = rc.get("authority_ref")
        off_ref = False
        if ref:
            want = subprocess.run(["git", "-C", str(path), "rev-parse", ref],
                                  capture_output=True, text=True)
            row["authority_ref"] = ref
            if want.returncode == 0 and want.stdout.strip() != head:
                off_ref = True
        if changed:
            row["state"] = RUNTIME_DIRTY
            row["dirty_count"] = len(changed)
        elif off_ref:
            row["state"] = RUNTIME_OFF_REF
        else:
            row["state"] = RUNTIME_CLEAN
        if changed and quarantine:
            row["quarantine"] = _quarantine(
                rc, quarantine_dir or str(Path.home() / ".hermes/quarantine"))
        rows.append(row)
    return rows


def check_live_dirs(dirs: list[dict]) -> list[dict]:
    """Audit authority=repo live directory roots for a nested git checkout.

    ``dirs`` are the entries from ``managed_manifest.load_managed_dirs``
    (authority=repo, kind=dir). A live root that contains ``.git`` is a
    dual-authority hazard: the same path is both a role deploy target and an
    independently-versioned repo, so a fix landed there is silently reverted by
    the next converge. authority=live roots are intentionally a checkout and are
    filtered out upstream.
    """
    rows: list[dict] = []
    for d in dirs:
        path = Path(os.path.expanduser(d.get("live_dir", "")))
        row = {"id": d.get("id"), "live_dir": str(path)}
        if not path.exists():
            row["state"] = LIVE_DIR_MISSING
        elif (path / ".git").exists():
            row["state"] = LIVE_DIR_IS_GIT
        else:
            row["state"] = LIVE_DIR_CLEAN
        rows.append(row)
    return rows


def _new_drift(rows: list[dict], state_path: str | None,
               extra: list[str] | None = None) -> list[str]:
    drifted = sorted(r["repo_path"] for r in rows
                     if r["state"] == DRIFTED_LIVE_NEWER)
    drifted += sorted(extra or [])
    if state_path:
        prev: list[str] = []
        try:
            prev = json.loads(Path(state_path).read_text()).get("drifted", [])
        except Exception:
            prev = []
        try:
            Path(state_path).parent.mkdir(parents=True, exist_ok=True)
            Path(state_path).write_text(json.dumps(
                {"drifted": drifted, "checked_at": datetime.now(timezone.utc).isoformat()}))
        except OSError:
            pass
        return [p for p in drifted if p not in set(prev)]
    return drifted


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--root", default=None, help="manifest repo root (default: auto)")
    ap.add_argument("--base-ref", default="origin/master")
    ap.add_argument("--worktree", default=None)
    ap.add_argument("--manifest", default=None)
    ap.add_argument("--include-live", action="store_true")
    ap.add_argument("--no-fail", action="store_true")
    ap.add_argument("--fail-on", choices=["live-newer", "any", "none"],
                    default="live-newer",
                    help="which drift blocks (default: unmanaged live edits)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--ledger", default=None)
    ap.add_argument("--state", default=str(Path.home() / ".hermes/bot/repo_drift_state.json"))
    ap.add_argument("--runtime", dest="runtime", action="store_true", default=True,
                    help="audit runtime_checkouts (default: on)")
    ap.add_argument("--no-runtime", dest="runtime", action="store_false")
    ap.add_argument("--runtime-gate", action="store_true",
                    help="only check runtime checkouts; exit non-zero if a blocking "
                         "one is dirty or off its authoritative ref (deploy preflight)")
    ap.add_argument("--quarantine", action="store_true",
                    help="preserve dirty runtime checkouts (patch + untracked tar + "
                         "backup branch) without mutating them")
    ap.add_argument("--quarantine-dir",
                    default=str(Path.home() / ".hermes/quarantine"))
    ap.add_argument("--auto-converge", action="store_true",
                    help="queue one converge when drift is deploy-only; refuse "
                         "(and alert) on manual/unmanaged live edits")
    ap.add_argument("--converge-playbook", default="playbook.yml",
                    help="playbook to enqueue (default: playbook.yml)")
    ap.add_argument("--converge-ttl", type=int, default=21600,
                    help="do not re-enqueue the same plan within this many "
                         "seconds (default 6h)")
    ap.add_argument("--converge-stamp",
                    default=str(Path.home() / ".hermes/bot/repo_drift_converge_stamp.json"))
    ap.add_argument("--converge-cmd", default=None,
                    help="path to converge_request.sh (default: repo script)")
    args = ap.parse_args(argv)

    root = Path(args.root) if args.root else mm.repo_root()
    repo = args.repo or str(root)
    if not Path(repo).exists():
        print(f"repo_drift_check: repo not found: {repo}", file=sys.stderr)
        return 2
    man = mm.load(args.manifest) if args.manifest else mm.load()

    # Runtime checkouts (gateway editable install, engine live tree) are not
    # repo->live file mappings; audit them separately.
    rt_rows: list[dict] = []
    if args.runtime or args.runtime_gate:
        rt_rows = check_runtime_checkouts(
            mm.load_runtime_checkouts(man), quarantine=args.quarantine,
            quarantine_dir=args.quarantine_dir)
    rt_block = [r for r in rt_rows
                if r.get("blocking", True) and r.get("state") in RUNTIME_BLOCK_STATES]
    # D-162: whether a dirty runtime checkout BLOCKS is the manifest's decision
    # (`blocking`), and the same decision must govern what the auditor writes to
    # the fleet-wide state file. `--runtime-gate` already honours the flag; the
    # state write did not, so a `blocking: false` checkout (hermes-bot, declared
    # report-only until its historical dirty tree is reconciled at L8) wrote
    # `runtime:hermes-bot` into repo_drift_state.json — and that file is exactly
    # what gate_engine.live_drift_paths() reads for the no_live_drift gate. One
    # report-only checkout therefore blocked the gate for EVERY code card on
    # every board (observed 2026-09-22, fleet-wide, from the moment the runtime
    # audit landed in 1349ce3e at 16:30Z), which is the opposite of what the
    # flag asks for. Non-blocking dirtiness stays fully visible: the stdout
    # report, the ledger row (`runtime: [...]` with its state) and the
    # quarantine artifacts are all unchanged. It just stops claiming the
    # authority=repo drift that the gate is actually about.
    rt_drift_ids = [f"runtime:{r['id']}" for r in rt_block]
    rt_counts = summarise([{"state": r["state"]} for r in rt_rows])

    # authority=repo live dirs must not be git checkouts (dual-authority hazard).
    live_dir_rows = check_live_dirs(mm.load_managed_dirs(man))
    live_dir_block = [r for r in live_dir_rows
                      if r["state"] in LIVE_DIR_BLOCK_STATES]
    live_dir_drift_ids = [f"livedir:{r['id']}" for r in live_dir_block]

    if args.runtime_gate:
        gate_fail = (bool(rt_block) or bool(live_dir_block)) and not args.no_fail
        ts = datetime.now(timezone.utc).isoformat()
        if args.json:
            print(json.dumps({"ts": ts,
                              "runtime_gate": "FAIL" if gate_fail else "PASS",
                              "counts": rt_counts, "runtime": rt_rows,
                              "live_dirs": live_dir_rows}, indent=2))
        else:
            for r in rt_rows:
                extra = f" ({r['dirty_count']} changed)" if r.get("dirty_count") else ""
                flag = "BLOCK" if (r.get("blocking", True)
                                   and r.get("state") in RUNTIME_BLOCK_STATES) else "    "
                print(f"  {flag} runtime {r['id']}: {r['state']}{extra}")
            for r in live_dir_rows:
                flag = "BLOCK" if r["state"] in LIVE_DIR_BLOCK_STATES else "    "
                print(f"  {flag} live-dir {r['id']}: {r['state']}  {r['live_dir']}")
            if gate_fail:
                print("repo_drift_check: runtime gate FAIL — dirty/off-ref runtime "
                      "checkout or dual-authority live deploy dir. Land the change "
                      "in the repo; scripts/deploy.sh refuses until it is reconciled.",
                      file=sys.stderr)
        return 1 if gate_fail else 0

    entries = mm.expand(man, root)
    read_base = base_reader(repo, args.base_ref, args.worktree)
    rule_meta = {r.get("id"): r for r in (man.get("rules") or [])}
    rows = audit(entries, read_base, repo=repo, base_ref=args.base_ref,
                 include_live=args.include_live, rule_meta=rule_meta)
    counts = summarise(rows)
    fail_states = {"none": set(),
                   "any": {DRIFTED_LIVE_NEWER, DRIFTED_REPO_NEWER},
                   "live-newer": {DRIFTED_LIVE_NEWER}}[args.fail_on]
    live_newer = [r for r in rows if r["state"] == DRIFTED_LIVE_NEWER
                  and r["authority"] == "repo"]
    repo_newer = [r for r in rows if r["state"] == DRIFTED_REPO_NEWER
                  and r["authority"] == "repo"]
    blocking = [r for r in rows if r["state"] in fail_states
                and r["authority"] == "repo"]
    plan = reconcile_plan(rows)
    new = _new_drift(rows, args.state, extra=rt_drift_ids + live_dir_drift_ids)

    ts = datetime.now(timezone.utc).isoformat()
    if args.ledger:
        try:
            Path(args.ledger).parent.mkdir(parents=True, exist_ok=True)
            with open(args.ledger, "a") as fh:
                fh.write(json.dumps(
                    {"ts": ts, "base_ref": args.base_ref, "counts": counts,
                     "live_newer": [r["repo_path"] for r in live_newer],
                     "repo_newer": [r["repo_path"] for r in repo_newer],
                     "runtime": rt_rows}) + "\n")
        except OSError:
            pass

    if args.json:
        print(json.dumps({"ts": ts, "base_ref": args.base_ref, "counts": counts,
                          "fail_on": args.fail_on, "new_drift": new,
                          "plan": plan,
                          "runtime": rt_rows, "live_dirs": live_dir_rows,
                          "rows": rows}, indent=2))
    else:
        print(f"repo-drift vs {args.base_ref}: " +
              " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
        print("reconcile plan: " +
              " ".join(f"{k}={v}" for k, v in plan["counts"].items()))
        if plan[ACTION_DEPLOY]:
            print(f"deploy via ansible ({len(plan[ACTION_DEPLOY])}) — "
                  "authority=repo, converge fast-forwards live:")
            for r in plan[ACTION_DEPLOY]:
                print(f"  - {r['repo_path']}")
        if plan[ACTION_INSTALL]:
            print(f"install repo->live ({len(plan[ACTION_INSTALL])}) — "
                  "authority=repo, absent from live (owner_role installs):")
            for r in plan[ACTION_INSTALL]:
                print(f"  - {r['repo_path']}  [{r.get('rule_id')}]")
        if plan[ACTION_COMMIT_BACK]:
            print(f"commit back ({len(plan[ACTION_COMMIT_BACK])}) — "
                  "authority=live, live is genuinely newer:")
            for r in plan[ACTION_COMMIT_BACK]:
                print(f"  - {r['repo_path']}")
        if plan[ACTION_MANUAL]:
            print(f"manual / unmanaged live edit ({len(plan[ACTION_MANUAL])}) — "
                  "authority=repo, never auto-reverted:")
            for r in plan[ACTION_MANUAL]:
                print(f"  - {r['repo_path']}")
        if plan[ACTION_LIVE_STALE]:
            print(f"mirror ahead of live ({len(plan[ACTION_LIVE_STALE])}) — "
                  "authority=live, live is NOT reverted:")
            for r in plan[ACTION_LIVE_STALE]:
                print(f"  - {r['repo_path']}")
        if plan["unmapped"]:
            # Structural guard (review finding F1): a state the auditor emits
            # with no action is a BUG, never silence.
            print(f"UNMAPPED audit rows ({len(plan['unmapped'])}) — no action "
                  "defined; fix reconcile_plan's _ACTION_MAP:")
            for r in plan["unmapped"]:
                print(f"  - [{r.get('authority')}/{r.get('state')}] "
                      f"{r.get('repo_path')}")
        if new:
            print(f"NEW unmanaged live edits ({len(new)}):")
            for p in new:
                print(f"  - {p}")
        elif live_newer:
            print(f"unmanaged live edits ({len(live_newer)}):")
            for r in live_newer:
                print(f"  - {r['repo_path']}{_attribution(r)}")
        if repo_newer:
            print(f"pending deploy ({len(repo_newer)}) — repo ahead, run scripts/deploy.sh:")
            for r in repo_newer:
                print(f"  - {r['repo_path']}{_attribution(r)}")
        for r in rt_rows:
            if r.get("state") == RUNTIME_CLEAN:
                continue
            extra = f" ({r['dirty_count']} changed)" if r.get("dirty_count") else ""
            print(f"runtime {r['id']}: {r['state']}{extra}  {r['runtime_path']}")
            if r.get("quarantine"):
                for k, v in r["quarantine"].items():
                    if k != "ts":
                        print(f"    quarantined {k}: {v}")
        for r in live_dir_rows:
            if r["state"] == LIVE_DIR_CLEAN:
                continue
            print(f"live-dir {r['id']}: {r['state']}  {r['live_dir']}")

    if args.auto_converge:
        cmd = (args.converge_cmd
               or str(root / "scripts" / "fleet" / "converge_request.sh"))
        status, detail, _ = run_auto_converge(
            plan, playbook=args.converge_playbook, cmd=cmd,
            stamp=Path(args.converge_stamp), ttl_s=args.converge_ttl,
            blockers=len(rt_block) + len(live_dir_block))
        if status == "converge":
            print(f"auto-converge: queued {args.converge_playbook} ({detail})")
        elif status == "skip":
            print(f"auto-converge: {detail}")
        elif status == "noop":
            print("auto-converge: nothing to do")
        else:
            msg = f"repo drift auto-converge {status}: {detail}"
            print(msg, file=sys.stderr)
            _alert(f"⚠️ {msg}")
            return 1

    if (rt_block or live_dir_block) and not args.no_fail:
        parts = []
        if rt_block:
            parts.append("dirty/off-ref runtime checkout "
                         f"({', '.join(r['id'] for r in rt_block)})")
        if live_dir_block:
            parts.append("dual-authority live deploy dir "
                         f"({', '.join(r['id'] for r in live_dir_block)})")
        print("repo_drift_check: FAIL — " + "; ".join(parts) +
              ". Land the change in the repo; the live copy must equal the repo.",
              file=sys.stderr)
        return 1
    if blocking and not args.no_fail:
        print("repo_drift_check: FAIL — unmanaged live edits to authority=repo "
              "files; snapshot live→repo or revert live.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
