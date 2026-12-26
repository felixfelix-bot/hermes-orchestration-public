#!/usr/bin/env python3
"""kanban_git.py — git-backed shared kanban (ADR-013).

Nodes share one board through a **private git repo** of per-task JSON files, so
any node can dispatch independently **without duplicate work**:

  export  — publish every board's tasks as ``boards/<board>/tasks/<id>.json``
            (+ ``board.json`` + ``index.json``) into the kanban git repo.
  claim   — optimistically claim a task for this node (a claim file in the repo
            + the durable fleet_ownership ledger). Returns won/lost, so two
            nodes never both start the same task.
  import  — apply **forward status transitions** from the repo back into the
            local SQLite, conservatively (status-only; never touch a task that
            is running/claimed locally). Default is dry-run.
  sync    — export -> git commit -> pull --rebase -> push.
            Self-limiting: after a successful push, if the mirror has grown past
            the auto-compact thresholds (commits > 200, packs > 10, or size >
            200 MB) it squashes the local history to ONE commit (the current
            tree) and force-pushes the result. If ``pull --rebase`` fails
            because a peer rewrote the remote history (non-fast-forward), it
            falls back to ``git fetch`` + ``git reset --hard origin/<branch>``
            — safe because the worktree is regenerated from board DBs on every
            export — and continues, logging which path was taken.
  compact — collapse the mirror history into ONE commit holding the CURRENT
            tree, using bare-repo-safe plumbing (``git commit-tree`` +
            ``git update-ref`` + ``git reflog expire`` + ``git gc``). Never
            uses ``git checkout``, so it works on a bare repo (the peer-host
            mirror has no worktree). Prints before/after object+pack+size.

The kanban state repo is separate from hermes-orchestration so task churn never
pollutes code history. History of a state mirror has no value — only the
current tree matters (the 2026-10-06 2.5 GB / 18M-object bloat was pure append
history), hence compact + auto-compact. Config: ``~/.hermes/bot/kanban_git.json``
``{"repo": "~/hermes-kanban", "boards_root": "~/.hermes/kanban/boards"}``.

CLI:
  kanban_git.py export  [--board B] [--repo R] [--boards-root P]
  kanban_git.py claim   <board> <task_id> [--node N] [--ttl S] [--repo R]
  kanban_git.py import  [--board B] [--apply] [--repo R] [--boards-root P]
  kanban_git.py sync    [--board B] [--repo R] [--boards-root P]
  kanban_git.py compact [--repo R]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", os.path.expanduser("~/.hermes")))
DEFAULT_BOARDS_ROOT = HERMES / "kanban" / "boards"
DEFAULT_REPO = Path(os.path.expanduser("~/hermes-kanban"))
DEFAULT_CLAIM_TTL = 3600
# forward-only status order (lower = earlier). Unknown statuses fall back to -1.
STATUS_ORDER = {"todo": 0, "triage": 0, "ready": 1, "running": 2,
                "blocked": 2, "done": 3, "failed": 3, "cancelled": 3}
# Runtime-only columns never materialized from the shared repo: a task pulled
# onto a fresh node must be unclaimed/unstarted locally.
RUNTIME_NULL_COLS = {"worker_pid", "claim_lock", "claim_expires",
                     "last_heartbeat_at", "current_run_id"}


def _hermes_bin() -> str:
    b = os.environ.get("HERMES_BIN")
    if b and Path(b).exists():
        return b
    # Install layouts differ across nodes (venv/bin, nested .hermes/bin, ~/.local/bin).
    for p in (
        HERMES / "hermes-agent" / "venv" / "bin" / "hermes",
        HERMES / "hermes-agent" / ".hermes" / "bin" / "hermes",
        Path(os.path.expanduser("~/.local/bin/hermes")),
        Path("/usr/local/bin/hermes"),
    ):
        if p.exists():
            return str(p)
    return "hermes"


def _read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def _write_json_atomic(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, p)


def load_config() -> dict:
    cfg = _read_json(HERMES / "bot" / "kanban_git.json", {}) or {}
    return {
        "repo": Path(os.path.expanduser(cfg.get("repo", str(DEFAULT_REPO)))),
        "boards_root": Path(os.path.expanduser(cfg.get("boards_root", str(DEFAULT_BOARDS_ROOT)))),
    }


def _boards(boards_root: Path, only: str | None) -> list[str]:
    out = []
    for d in sorted(boards_root.iterdir()):
        if not d.is_dir() or d.name.startswith(("_", ".")):
            continue
        if not (d / "kanban.db").exists():
            continue
        if only and d.name != only:
            continue
        out.append(d.name)
    return out


def _db_tasks(db: Path) -> list[dict]:
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("select * from tasks").fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        con.close()
    # SQLite columns may be BLOB; a task ``body`` stored as bytes makes
    # ``json.dumps`` fail in ``export`` (2026-10-07: two boards carried a blob
    # body and the whole sync died with "Object of type bytes is not JSON
    # serializable"). Decode any bytes to text (replace) so the state mirror is
    # always JSON-serializable.
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        out.append({k: (v.decode("utf-8", "replace") if isinstance(v, bytes) else v)
                    for k, v in d.items()})
    return out


def export(repo: Path, boards_root: Path, only: str | None = None) -> int:
    """Write per-task JSON for every board. Returns number of files written."""
    written = 0
    for board in _boards(boards_root, only):
        bdir = repo / "boards" / board
        # board definition (repo already tracks it, but keep a copy in the state repo)
        bjson = boards_root / board / "board.json"
        if bjson.exists():
            _write_json_atomic(bdir / "board.json", _read_json(bjson, {}))
        tasks = _db_tasks(boards_root / board / "kanban.db")
        index = {}
        for t in tasks:
            tid = str(t.get("id", ""))
            if not tid:
                continue
            t["_board"] = board
            # No per-export timestamp here: a volatile ``_exported_at`` made
            # every sync rewrite all ~6.5k task files (17M-object history
            # bloat, 2026-10-06). The sync time lives in the commit message.
            dest = bdir / "tasks" / f"{tid}.json"
            if _read_json(dest) != t:
                _write_json_atomic(dest, t)
                written += 1
            index[tid] = {"status": t.get("status"), "assignee": t.get("assignee"),
                          "title": t.get("title")}
        _write_json_atomic(bdir / "index.json", index)
    return written


def _claims(repo: Path) -> list[dict]:
    out = []
    cdir = repo / "claims"
    if cdir.is_dir():
        for f in sorted(cdir.glob("*.json")):
            c = _read_json(f, {})
            if isinstance(c, dict):
                out.append(c)
    return out


def claim(repo: Path, board: str, task_id: str, node: str,
          ttl: int = DEFAULT_CLAIM_TTL) -> bool:
    """Claim a task for `node`. True if we won, False if another node holds it."""
    now = int(time.time())
    key = f"{board}__{task_id}"
    for c in _claims(repo):
        if c.get("key") != key:
            continue
        if c.get("node") == node:
            return True  # we already hold it
        if int(c.get("expires", 0)) > now:
            return False  # another node holds a live claim
    _write_json_atomic(repo / "claims" / f"{key}.json",
                       {"key": key, "board": board, "task_id": task_id,
                        "node": node, "ts": now, "expires": now + ttl})
    # mirror to the durable ledger + local lock (best-effort)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import fleet_ownership  # type: ignore
        fleet_ownership.record(task_id, node, "claimed")  # type: ignore[attr-defined]
    except Exception:
        pass
    return True


def import_status(repo: Path, boards_root: Path, only: str | None = None,
                  apply: bool = False, node: str = "") -> int:
    """Apply forward status transitions from the repo into local SQLite.

    Conservative: status-only; skips tasks that are `running` locally for another
    node, and never moves a task backwards. Returns the number of changes."""
    changes = 0
    for board in _boards(boards_root, only):
        tdir = repo / "boards" / board / "tasks"
        if not tdir.is_dir():
            continue
        db = boards_root / board / "kanban.db"
        con = sqlite3.connect(str(db))
        try:
            for f in sorted(tdir.glob("*.json")):
                rec = _read_json(f, {})
                tid = str(rec.get("id", ""))
                new = rec.get("status")
                if not tid or not new:
                    continue
                row = con.execute("select status from tasks where id=?", (tid,)).fetchone()
                if not row:
                    continue
                cur = row[0]
                if cur == new:
                    continue
                # never move backwards; never override a running local task
                if STATUS_ORDER.get(new, -1) < STATUS_ORDER.get(cur, -1):
                    continue
                if cur == "running" and rec.get("worker_pid"):
                    continue
                changes += 1
                if apply:
                    con.execute("update tasks set status=? where id=?", (new, tid))
            if apply and changes:
                con.commit()
        finally:
            con.close()
    return changes


def materialize(repo: Path, boards_root: Path, only: str | None = None,
                apply: bool = False) -> dict:
    """Create boards + tasks on this node from the shared repo (ADR-013).

    The counterpart to ``export`` for a node that does not have the board yet:
    creates the board via the official CLI (real schema/registry) and inserts
    tasks with ``INSERT OR IGNORE`` (local edits never clobbered). Runtime-only
    columns are forced inactive so a pulled task is never pre-claimed.
    Dry-run by default. Returns ``{boards_created, tasks_created, skipped}``.
    """
    stats = {"boards_created": 0, "tasks_created": 0, "skipped": 0}
    root = repo / "boards"
    if not root.is_dir():
        return stats
    for bdir in sorted(root.iterdir()):
        slug = bdir.name
        if not bdir.is_dir() or (only and slug != only):
            continue
        tdir = bdir / "tasks"
        if not tdir.is_dir():
            continue
        target = boards_root / slug
        db = target / "kanban.db"
        board_json = _read_json(bdir / "board.json", {}) or {}
        if not db.exists():
            stats["boards_created"] += 1
            if not apply:
                stats["tasks_created"] += len(list(tdir.glob("*.json")))
                continue
            name = board_json.get("name") or slug
            cmd = [_hermes_bin(), "kanban", "boards", "create", slug, "--name", name]
            if board_json.get("description"):
                cmd += ["--description", str(board_json["description"])]
            if board_json.get("default_workdir"):
                cmd += ["--default-workdir", str(board_json["default_workdir"])]
            subprocess.run(cmd, capture_output=True, text=True)
            if not db.exists():  # fallback: init the schema directly
                target.mkdir(parents=True, exist_ok=True)
                subprocess.run([_hermes_bin(), "kanban", "--board", slug, "init"],
                               capture_output=True, text=True)
            if board_json:
                _write_json_atomic(target / "board.json", board_json)
        if not db.exists():
            stats["skipped"] += 1
            continue
        con = sqlite3.connect(str(db))
        try:
            # Never collide with the gateway's own writer: WAL + a long busy
            # timeout. A fresh board is created then populated in one pass; the
            # gateway may open it concurrently, so these pragmas matter.
            con.execute("PRAGMA busy_timeout=30000")
            con.execute("PRAGMA journal_mode=WAL")
            cols = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
            for f in sorted(tdir.glob("*.json")):
                rec = _read_json(f, {}) or {}
                if not rec.get("id") or not rec.get("title") or not rec.get("status"):
                    stats["skipped"] += 1
                    continue
                data = {k: v for k, v in rec.items()
                        if k in cols and k not in RUNTIME_NULL_COLS}
                if "workspace_kind" in cols and not data.get("workspace_kind"):
                    data["workspace_kind"] = "scratch"
                if not apply:
                    exists = con.execute("SELECT 1 FROM tasks WHERE id=?",
                                         (rec["id"],)).fetchone()
                    if not exists:
                        stats["tasks_created"] += 1
                    continue
                placeholders = ",".join("?" for _ in data)
                cur = con.execute(
                    f"INSERT OR IGNORE INTO tasks({','.join(data)}) VALUES({placeholders})",
                    list(data.values()))
                if cur.rowcount:
                    stats["tasks_created"] += 1
                # Heal urgency metadata on a task that was inserted before the
                # urgency columns existed (INSERT OR IGNORE skips it), and
                # release cards parked by the urgency_required gate solely
                # because they were unclassified.
                if "urgency" in cols and rec.get("urgency") is not None:
                    sets = {"urgency": rec.get("urgency")}
                    for k in ("urgency_deadline", "urgency_set_at", "urgency_source"):
                        if k in cols and rec.get(k) is not None:
                            sets[k] = rec.get(k)
                    cur = con.execute(
                        "UPDATE tasks SET " + ",".join(f"{k}=?" for k in sets)
                        + " WHERE id=? AND urgency IS NULL",
                        (*sets.values(), rec["id"]))
                    if cur.rowcount:
                        stats["healed"] = stats.get("healed", 0) + 1
                        if "urgency_source" in cols:
                            con.execute(
                                "UPDATE tasks SET status='ready' "
                                "WHERE id=? AND status='scheduled' "
                                "AND urgency_source='urgency-unclassified'",
                                (rec["id"],))
            if apply:
                con.commit()
        except sqlite3.Error:
            stats["skipped"] += 1
        finally:
            con.close()
    return stats


# Hard wall-clock bound for every git invocation. The 2026-10-06 node-g incident
# was a `git pull --rebase` that wedged for >1h holding a rebase + auto-gc,
# feeding an inode blowup. A network git op must never run unbounded.
GIT_TIMEOUT_S = int(os.environ.get("KANBAN_GIT_TIMEOUT_S", "120"))

# Persisted refresh governor. The unit runs once per activation (process exit between
# runs), so an in-process counter can NEVER advance: a module global would be 0 every
# time and `n % 6 == 0` would be unreachable — "fetch every 6th run" would silently mean
# "never fetch". State must live on disk, keyed per repo.
REFRESH_EVERY_S = int(os.environ.get("KANBAN_REFRESH_EVERY_S", str(6 * 20 * 60)))


def _refresh_state_path(repo: Path) -> Path:
    return Path(os.path.expanduser(
        os.environ.get("KANBAN_REFRESH_STATE", "~/.hermes/state/kanban_git_refresh.json")))


def _read_refresh_state(p: Path) -> dict:
    """Load the state map, tolerating ANY malformed content.

    A reviewer caught that `[]` (valid JSON, wrong type) raised AttributeError and
    `null` values raised TypeError. State corruption must never wedge the sync, and it
    must never make a repo look "recently refreshed" when it was not.
    """
    try:
        st = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(st, dict):
        return {}
    out = {}
    for k, v in st.items():
        try:
            ts = float(v)
        except (TypeError, ValueError):
            continue                     # drop unusable entries, keep the rest
        # float("nan") and float("inf") parse fine and BOTH compare False against any
        # threshold, so a single NaN entry would silently suppress remote integration
        # FOREVER. Python's json also accepts bare NaN/Infinity literals. Only finite
        # values are usable; reject them at load.
        if not math.isfinite(ts):
            continue
        out[str(k)] = ts
    return out


def _refresh_due(repo: Path) -> bool:
    """True when it has been REFRESH_EVERY_S since the last SUCCESSFUL integration."""
    last = _read_refresh_state(_refresh_state_path(repo)).get(str(repo), 0.0)
    now = time.time()
    if last > now:
        # A timestamp in the future (clock step backwards, or a corrupt/hostile value)
        # must NOT hide drift until that moment plus an interval. Treat it as due.
        return True
    return (now - last) >= REFRESH_EVERY_S


def _mark_refreshed(repo: Path) -> None:
    """Atomically record a successful integration.

    Read-modify-write is serialised by an exclusive lock and published with
    os.replace, so concurrent syncs cannot lose each other's timestamps and a reader
    can never observe a truncated file.
    """
    p = _refresh_state_path(repo)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        lock = p.with_suffix(p.suffix + ".lock")
        with open(lock, "w") as lf:
            try:
                import fcntl
                fcntl.flock(lf, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass                     # lock is best-effort; replace is still atomic
            st = _read_refresh_state(p)
            st[str(repo)] = time.time()
            tmp = p.with_suffix(f".{os.getpid()}.tmp")
            with open(tmp, "w") as tf:
                json.dump(st, tf, indent=1, sort_keys=True)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp, p)           # atomic publish
    except OSError:
        pass


def stat_is_link(mode: int) -> bool:
    return (mode & 0o170000) == 0o120000


def stat_is_reg(mode: int) -> bool:
    return (mode & 0o170000) == 0o100000


def _snapshot_tree(repo: Path, gitdir: Path) -> str | None:
    """Copy the current working tree to a durable snapshot dir. None if it cannot be made.

    Must work with an UNMERGED index (where `git stash create` refuses), so it copies raw
    file bytes rather than going through git's stash machinery. Returns the snapshot path.
    """
    root = Path(os.path.expanduser(os.environ.get(
        "KANBAN_RECOVERY_SNAPSHOTS", "~/.hermes/state/kanban_recovery")))
    dest = root / f"{int(time.time())}-{os.getpid()}"
    try:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "_meta").mkdir(exist_ok=True)
        # every tracked/untracked-but-not-ignored file that differs from HEAD, plus the
        # conflict markers themselves, so nothing is lost regardless of what abort does
        listing = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        if listing.returncode != 0:
            return None
        raw = listing.stdout or ""
        paths = []
        for entry in raw.split("\0"):
            if len(entry) > 3:
                paths.append(entry[3:])
        for rel in paths:
            src = repo / rel
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            # lstat, never is_file(): is_file() FOLLOWS symlinks and returns False for a
            # dangling one, so a changed-but-unresolvable symlink was silently skipped
            # while the snapshot still reported success (review round 8). Preserve the
            # LINK ITSELF via readlink, so the target string survives even when it does not
            # resolve. Anything unpreservable fails the snapshot (fail closed).
            st = os.lstat(src)
            if stat_is_link(st.st_mode):
                # Symlink targets live in a SEPARATE namespace: writing them to
                # `<rel>.symlink` collides with a legitimate tracked file of that name and
                # one would overwrite the other (review round 9).
                target = os.readlink(src)
                meta = dest / "_meta" / "symlinks" / rel
                meta.parent.mkdir(parents=True, exist_ok=True)
                meta.write_text(target)
            elif stat_is_reg(st.st_mode):
                out.write_bytes(src.read_bytes())
            # anything else (fifo/socket/device): not user data, skip
        # also keep git's own view of the conflicted index for forensics
        idx = gitdir / "index"
        if idx.is_file():
            (dest / "_meta" / "index.snapshot").write_bytes(idx.read_bytes())
        # and, when the index is merged enough for it, a real stash object we can re-apply
        snap = _git(repo, "stash", "create", timeout=30)
        snap_sha = (snap.stdout or "").strip()
        if snap.returncode == 0 and snap_sha:
            ref = f"refs/kanban-recovery/{int(time.time())}"
            if _git(repo, "update-ref", ref, snap_sha, timeout=30).returncode == 0:
                (dest / "_meta" / "stash-ref.txt").write_text(ref + "\n")
        return str(dest)
    except OSError:
        return None


def _recover_interrupted(repo: Path) -> str:
    """Clear git state left by an interrupted sync. Returns what was recovered.

    Order matters: a rebase interrupted by SIGKILL leaves the index CONFLICTED (UU) and
    the tree dirty, so the tree can only be assessed for "your own edits" AFTER the
    rebase has been aborted. Aborting first also guarantees we never pop a stash onto a
    half-merged tree.

    Never performs destructive cleanup. A failed or unsafe recovery raises with an
    actionable message and leaves the stash intact; anything else risks discarding work
    this script did not create (review round 5 reproduced that data loss).
    """
    gitdir = Path((_git(repo, "rev-parse", "--git-dir").stdout or ".git").strip() or ".git")
    if not gitdir.is_absolute():
        gitdir = repo / gitdir
    done = []

    # 1. abort any interrupted rebase (the conflicts it leaves are NOT user edits).
    #    `--abort` also REVERTS tracked files to their pre-rebase contents, so any edit
    #    made after the rebase stopped would be silently discarded (review round 6). Take
    #    a durable snapshot of the current tree FIRST and anchor it to a ref, so nothing
    #    is unrecoverable no matter what the abort does.
    for marker in ("rebase-merge", "rebase-apply"):
        if (gitdir / marker).exists():
            # `git stash create` REFUSES when the index has unmerged entries ("needs
            # merge"), which is exactly the state an interrupted rebase leaves. Relying on
            # it alone failed open: the snapshot silently did not exist and the abort then
            # discarded tracked edits. Snapshot the raw files instead — that works on an
            # unresolved index — and refuse to abort if we cannot capture them.
            snap_dir = _snapshot_tree(repo, gitdir)
            if snap_dir is None:
                raise SystemExit(
                    "kanban_git: cannot snapshot the working tree before aborting the "
                    "interrupted rebase; refusing to abort (that would discard tracked "
                    "edits made since). Manual repair required.")
            done.append(f"tree snapshot {snap_dir}")
            r = _git(repo, "rebase", "--abort", timeout=30)
            if r.returncode != 0:
                raise SystemExit(
                    f"kanban_git: cannot abort leftover {marker} in {gitdir} "
                    f"({(r.stderr or '').strip()[:120]}); manual repair required")
            done.append("rebase aborted")

    # 2. a preserved autostash: restore only onto a tree the abort left clean
    stash = _git(repo, "stash", "list", "--format=%gd %s")
    if stash.returncode == 0:
        entry = None
        for line in (stash.stdout or "").splitlines():
            if "autostash" in line:
                entry = line.split()[0]          # e.g. stash@{0}
                break
        if entry:
            status = _git(repo, "status", "--porcelain")
            if status.returncode != 0:
                raise SystemExit(
                    "kanban_git: cannot read working-tree status; refusing autostash "
                    "recovery — manual repair required.")
            if (status.stdout or "").strip():
                raise SystemExit(
                    "kanban_git: working tree still dirty after aborting the interrupted "
                    "rebase, and a preserved autostash exists. Refusing to pop (that would "
                    "either fail or overwrite your edits). Inspect the tree, then run "
                    f"`git stash pop {entry}` — manual repair required.")
            popped = _git(repo, "stash", "pop", entry, timeout=60)
            if popped.returncode != 0:
                # No cleanup: a failed pop may have partially applied, and any attempt to
                # "tidy" it risks discarding real work.
                raise SystemExit(
                    "kanban_git: autostash could not be re-applied "
                    f"({(popped.stderr or '').strip()[:160]}); the stash is preserved at "
                    f"{entry}. Refusing to export/stage — manual repair required.")
            done.append("autostash restored")
    return ", ".join(done)


def _has_unpushed(repo: Path) -> bool:
    """True if HEAD carries commits the remote tracking branch does not have.

    A clean working tree is NOT proof there is nothing to send: a commit made before a
    crash/failed push leaves the tree clean and the branch ahead. Returning early on
    'nothing staged' would strand those commits forever.
    """
    branch = (_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout or "").strip()
    if not branch:
        return True
    upstream = _git(repo, "rev-parse", "--abbrev-ref", f"{branch}@{{upstream}}")
    if upstream.returncode != 0:
        return True                      # no upstream configured: cannot prove it is pushed
    # Count against the RESOLVED upstream, not a hardcoded origin/<branch>: a branch can
    # track another remote while origin/<branch> does not exist. A reviewer caught that a
    # failed rev-list returns empty stdout, which the old code read as "0 ahead" — that
    # FAILED OPEN, letting the no-op path strand unpushed commits.
    up = (upstream.stdout or "").strip()
    if not up:
        return True
    ahead = _git(repo, "rev-list", "--count", f"{up}..HEAD")
    if ahead.returncode != 0:
        return True                      # cannot prove synchronised => assume not
    try:
        return int((ahead.stdout or "").strip() or "0") > 0
    except ValueError:
        return True                      # unparseable => assume not


# Refuse to rebase/push a diverged clone. After a history squash, an old clone
# shares no ancestry with origin; a bare `git pull --rebase` would replay
# thousands of stale commits and push them back, re-bloating the shared repo
# (2026-10-08). 200 is far above any legitimate lead over origin.
MAX_DIVERGED_AHEAD = int(os.environ.get("KANBAN_MAX_DIVERGED_AHEAD", "200"))


def _git(repo: Path, *args: str, timeout: int | None = None) -> subprocess.CompletedProcess:
    if timeout is None:
        timeout = GIT_TIMEOUT_S
    try:
        return subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        err = exc.stderr
        if isinstance(err, bytes):
            err = err.decode(errors="replace")
        return subprocess.CompletedProcess(
            ["git", "-C", str(repo), *args], 124,
            out or "",
            (err or "") + f"\nkanban_git: git {' '.join(args)} timed out after {timeout}s")


def _bounded_gc(repo: Path) -> None:
    """Best-effort on-threshold loose-object gc after a sync (2026-10-06).

    The 5-min sync mints thousands of loose objects; without this the repo grows
    until it exhausts the filesystem inodes (node-e filled a 9.83M-inode ext4).
    The shipped `kanban_gc.sh --if-needed` only packs above KANBAN_GC_THRESHOLD
    and is serialized (flock) with the nightly timer. Failures are ignored — the
    nightly `kanban-gc.timer` is the backstop.
    """
    script = Path.home() / ".hermes" / "scripts" / "kanban_gc.sh"
    if not script.exists():
        return
    try:
        subprocess.run([str(script), "--repo", str(repo), "--if-needed"],
                       capture_output=True, text=True, timeout=600)
    except Exception:
        pass


def _divergence_guard(repo: Path, branch: str) -> int:
    """Return 0 if it is safe to pull/push, else 3 (diverged clone).

    Blocks two dangerous cases: no common ancestry with ``origin/<branch>``
    (an old clone after a history squash) and a local branch implausibly far
    ahead. Either would replay stale history and re-bloat the shared repo.
    """
    origin_ref = f"origin/{branch}"
    mb = _git(repo, "merge-base", "HEAD", origin_ref)
    if mb.returncode != 0 or not (mb.stdout or "").strip():
        print(f"kanban_git: {origin_ref} is unrelated to HEAD; refusing to "
              f"rebase/push (re-clone or reset this node)", file=sys.stderr)
        return 3
    r = _git(repo, "rev-list", "--count", f"{origin_ref}..HEAD")
    try:
        ahead = int((r.stdout or "0").strip())
    except ValueError:
        ahead = 0
    if ahead > MAX_DIVERGED_AHEAD:
        print(f"kanban_git: HEAD is {ahead} commits ahead of {origin_ref} "
              f"(> {MAX_DIVERGED_AHEAD}); refusing to push a diverged clone "
              f"(re-clone this node)", file=sys.stderr)
        return 3
    return 0


def sync(repo: Path, boards_root: Path, only: str | None = None) -> int:
    if not (repo / ".git").exists():
        print(f"kanban_git: {repo} is not a git repo", file=sys.stderr)
        return 2
    # Materialize any board this node is missing before exporting (ADR-013).
    # Startup recovery: a SIGTERM/SIGKILL/power loss mid-integration can leave a rebase,
    # an autostash or stale lock files behind. The abort path below only runs when a pull
    # RETURNS an error; a killed process never gets there. Recover BEFORE touching board
    # state or the index, otherwise this run would export/stage on top of a half-finished
    # integration.
    recovered = _recover_interrupted(repo)
    if recovered:
        print(f"kanban_git: recovered interrupted git state ({recovered})", file=sys.stderr)

    materialize(repo, boards_root, only, apply=True)
    written = export(repo, boards_root, only)
    _git(repo, "add", "-A")
    dirty = _git(repo, "diff", "--cached", "--quiet").returncode != 0
    # Is the local branch ahead of what the remote tracking ref knows about? A commit
    # that was made but never pushed (crash, network failure, SIGTERM) leaves the tree
    # CLEAN — so "nothing staged" does NOT mean "nothing to synchronise". Collapsing
    # those two into one early return would strand unpushed commits forever.
    unpushed = _has_unpushed(repo)
    if not dirty and not unpushed:
        # 2026-10-19: nothing to send. The old code still ran fetch + pull --rebase +
        # push EVERY cycle — 288 network round trips/day/node for a no-op, which is what
        # burned ~60 GB/day fleet-wide once a stale deployed copy made every sync look
        # dirty. Refresh state is PERSISTED (see _refresh_due) because this script runs
        # once per systemd activation; a module global would reset to 0 every process and
        # the periodic fetch would never fire.
        if _refresh_due(repo):
            # A plain `fetch` only moves remote-tracking refs — it does NOT bring remote
            # board changes into the working tree or the board DB, so integrate for real.
            # Every step is checked: a reviewer noted the first version marked the refresh
            # as successful even when fetch/pull failed, which SUPPRESSED the retry for a
            # full interval and could leave the repo mid-rebase.
            branch = (_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout or "").strip()
            if not branch or branch == "HEAD":
                print("kanban_git: detached HEAD; skipping remote integration", file=sys.stderr)
                return 0
            fetched = _git(repo, "fetch", "origin")
            if fetched.returncode != 0:
                print(f"kanban_git: fetch failed; will retry next run: "
                      f"{(fetched.stderr or '').strip()[:200]}", file=sys.stderr)
                return 0                  # do NOT mark refreshed: retry next time
            guard = _divergence_guard(repo, branch)
            if guard:
                print("kanban_git: divergence guard refused integration", file=sys.stderr)
                return guard              # do NOT mark refreshed
            pulled = _git(repo, "pull", "--rebase", "--autostash", "origin", branch)
            if pulled.returncode != 0:
                # Never leave the repo mid-rebase: that blocks every later sync.
                if (repo / ".git" / "rebase-merge").exists() or (
                        repo / ".git" / "rebase-apply").exists():
                    _git(repo, "rebase", "--abort", timeout=30)
                    print(f"kanban_git: aborted a conflicted rebase during refresh",
                          file=sys.stderr)
                else:
                    print(f"kanban_git: pull failed; will retry next run: "
                          f"{(pulled.stderr or '').strip()[:200]}", file=sys.stderr)
                return 0                  # do NOT mark refreshed
            materialize(repo, boards_root, only, apply=True)
            # Only a fully applied integration counts as refreshed.
            _mark_refreshed(repo)
            print("kanban_git: no local change; periodic remote integration done")
        else:
            print("kanban_git: no change; network skipped")
        return 0
    if _git(repo, "diff", "--cached", "--quiet").returncode != 0:
        _git(repo, "-c", "user.name=hermes-kanban", "-c",
             "user.email=operator@example.com",
             "commit", "-q", "-m", f"kanban: sync {time.strftime('%FT%TZ', time.gmtime())}")
    # Pull explicitly from origin/<branch>: a fresh node has no upstream tracking,
    # so a bare `git pull` fails and the node would diverge on an empty history.
    _git(repo, "fetch", "origin")  # best-effort
    branch = (_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout or "master").strip() or "master"
    guard = _divergence_guard(repo, branch)
    if guard:
        return guard
    path = "rebase"
    r = _git(repo, "pull", "--rebase", "--autostash", "origin", branch)  # best-effort
    if r.returncode != 0 and (
        (repo / ".git" / "rebase-merge").exists()
        or (repo / ".git" / "rebase-apply").exists()
    ):
        # A failed/timed-out rebase leaves the repo mid-rebase and blocks every
        # later sync. Abort it (--autostash restores the working tree) so the
        # next run starts clean.
        _git(repo, "rebase", "--abort", timeout=30)
        print(f"kanban_git: aborted a stuck rebase in {repo}", file=sys.stderr)
    if r.returncode != 0:
        # Divergence fallback: the remote history was rewritten by a peer's
        # `compact` (non-fast-forward). Rebase cannot apply local history onto a
        # rewritten base, so discard the local (regenerated) history and adopt
        # the remote tip. Safe: the working tree is rebuilt from board DBs every
        # export, so `git reset --hard` loses nothing but append commits.
        fr = _git(repo, "reset", "--hard", f"origin/{branch}")
        if fr.returncode == 0:
            path = "reset"
            print(f"kanban_git: pull --rebase diverged; fell back to "
                  f"fetch+reset --hard origin/{branch}", file=sys.stderr)
    _git(repo, "push", "origin", branch)  # best-effort
    # Drop any autostash left by `pull --rebase --autostash`: leftover stash
    # entries pin old history reachable, defeat compact/gc, and accumulate
    # (2026-10-07: 3 leftover autostash entries pinned ~5.7M objects and the
    # mirror could not be pruned back to its ~7k-object working set).
    _git(repo, "stash", "clear")
    # Self-limiting auto-compact: squash the mirror after a successful push when
    # it has grown past the bloat thresholds (2026-10-06 node-g incident).
    if should_auto_compact(repo):
        print(f"kanban_git: auto-compact threshold exceeded; compacting {repo}",
              file=sys.stderr)
        compact(repo)
    # On-threshold bounded gc (2026-10-06): pack loose objects above the
    # threshold via kanban_gc.sh (also run nightly by kanban-gc.timer).
    _bounded_gc(repo)
    return written


def _gitdir(repo: Path) -> Path:
    """Return the git directory for a repo, bare or not.

    A non-bare repo has ``repo/.git``; a bare repo (the peer-host mirror) has its
    git files directly under ``repo`` (a ``HEAD`` file, no ``.git``).
    """
    if (repo / ".git").exists():
        return repo / ".git"
    if (repo / "HEAD").exists():
        return repo
    return repo / ".git"  # fallback: caller will fail cleanly on is_git_repo


def _is_git_repo(repo: Path) -> bool:
    return (repo / ".git").exists() or (repo / "HEAD").exists()


def compact(repo: Path) -> int:
    """Collapse the mirror history into ONE commit holding the CURRENT tree.

    Bare-repo-safe plumbing (``git commit-tree`` + ``git update-ref``), never
    ``git checkout`` — the peer-host mirror has no worktree. History of a state
    mirror has no value; only the current tree matters. Returns 0 on success,
    non-zero on failure.
    """
    if not _is_git_repo(repo):
        print(f"kanban_git: {repo} is not a git repo", file=sys.stderr)
        return 2
    branch = (_git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout
              or "master").strip() or "master"
    tree = (_git(repo, "rev-parse", f"{branch}^{{tree}}").stdout or "").strip()
    if not tree:
        print(f"kanban_git: compact: no tree for branch {branch!r}", file=sys.stderr)
        return 1
    before = _repo_stats(repo)
    new_sha = (_git(repo, "-c", "user.name=hermes-kanban", "-c",
                    "user.email=operator@example.com",
                    "commit-tree", tree, "-m",
                    f"board sync (history squashed {time.strftime('%FT%TZ', time.gmtime())})")
               .stdout or "").strip()
    if not new_sha:
        print("kanban_git: compact: commit-tree produced no commit", file=sys.stderr)
        return 1
    _git(repo, "update-ref", f"refs/heads/{branch}", new_sha)
    _git(repo, "reflog", "expire", "--expire=now", "--all")
    # Memory-bounded gc: disable delta search so pruning a large mirror cannot
    # OOM. 2026-10-07: plain `git gc` on 15.5M objects hit a 1.9G peak and was
    # OOM-killed; with pack.window=0/pack.depth=0 the same prune ran in ~20s at
    # ~20MB RSS and took the mirror from 1.9 GB to 9 MB.
    _git(repo, "-c", "pack.window=0", "-c", "pack.depth=0",
         "gc", "--prune=now", "--quiet")
    after = _repo_stats(repo)
    print(f"kanban_git: compact {branch}: "
          f"objects {before['objects']}->{after['objects']}, "
          f"packs {before['packs']}->{after['packs']}, "
          f"size {before['size_mb']}->{after['size_mb']} MB")
    return 0


def _repo_stats(repo: Path) -> dict:
    """Lightweight repo weight snapshot: loose+packed objects, packs, size MB."""
    stats = {"objects": "?", "packs": "?", "size_mb": "?"}
    p = _git(repo, "count-objects", "-vH", timeout=60)
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("count:"):
            stats["objects"] = line.split(":", 1)[1].strip()
        elif line.startswith("in-pack:"):
            stats["objects"] = line.split(":", 1)[1].strip()
        elif line.startswith("packs:"):
            stats["packs"] = line.split(":", 1)[1].strip()
    try:
        stats["size_mb"] = str(round(_gitdir_size_mb(repo), 1))
    except OSError:
        stats["size_mb"] = "?"
    return stats


def _gitdir_size_mb(repo: Path) -> float:
    """Total size of the repo's git dir in MiB (loose objects + packs)."""
    gitdir = _gitdir(repo)
    total = 0
    for root, _dirs, files in os.walk(gitdir):
        for f in files:
            fp = Path(root) / f
            try:
                total += fp.stat().st_size
            except OSError:
                continue
    return total / (1024 * 1024)


def _commit_count(repo: Path) -> int:
    """Number of commits reachable from HEAD (mirror history length)."""
    p = _git(repo, "rev-list", "--count", "HEAD", timeout=60)
    try:
        return int((p.stdout or "").strip() or 0)
    except ValueError:
        return 0


def _pack_count(repo: Path) -> int:
    """Number of pack files in the repo (a proxy for gc churn)."""
    packdir = _gitdir(repo) / "objects" / "pack"
    if not packdir.is_dir():
        return 0
    return len(list(packdir.glob("*.pack")))


# Auto-compact thresholds (2026-10-06 node-g): a state mirror should stay tiny.
AUTO_COMPACT_COMMITS = 200
AUTO_COMPACT_PACKS = 10
AUTO_COMPACT_SIZE_MB = 200.0


def should_auto_compact(repo: Path) -> bool:
    """True when the mirror has grown past any auto-compact threshold.

    Pure decision over measured repo weight; the thresholds are module constants
    so the boundary tests can pin them exactly.
    """
    try:
        size_mb = _gitdir_size_mb(repo)
    except OSError:
        size_mb = 0.0
    return (_commit_count(repo) > AUTO_COMPACT_COMMITS
            or _pack_count(repo) > AUTO_COMPACT_PACKS
            or size_mb > AUTO_COMPACT_SIZE_MB)


def maintenance(repo: Path) -> int:
    """Reclaim disk + inodes in the kanban git repo.

    2026-10-06 node-g: 4.44M loose objects (~1.9M inodes) plus a stale gc.pid from
    a crashed gc wedged the repo and exhausted the filesystem's inodes. Safe on
    a live repo: clears a STALE lock, drops leftover temp packs, then runs a
    bounded ``git gc --prune=now``.
    """
    if not (repo / ".git").exists():
        print(f"kanban_git: {repo} is not a git repo", file=sys.stderr)
        return 2
    gitdir = repo / ".git"

    def _count_loose() -> str:
        p = _git(repo, "count-objects", "-v", timeout=60)
        for line in (p.stdout or "").splitlines():
            if line.startswith("count:"):
                return line.split(":", 1)[1].strip()
        return "?"

    before = _count_loose()

    gc_pid = gitdir / "gc.pid"
    if gc_pid.exists():
        try:
            age = time.time() - gc_pid.stat().st_mtime
        except OSError:
            age = 0.0
        if age > 300:
            gc_pid.unlink(missing_ok=True)
            print(f"kanban_git: removed stale gc.pid (age {int(age)}s)")
        else:
            print(f"kanban_git: gc.pid fresh (age {int(age)}s); skipping gc")
            return 0

    packdir = gitdir / "objects" / "pack"
    for pat in ("tmp_pack_*", ".tmp-*"):
        for p in list(packdir.glob(pat)):
            try:
                p.unlink()
                print(f"kanban_git: removed leftover {p.name}")
            except OSError:
                pass

    r = _git(repo, "-c", "pack.window=0", "-c", "pack.depth=0",
             "gc", "--prune=now", "--quiet",
             timeout=int(os.environ.get("KANBAN_GIT_GC_TIMEOUT_S", "1800")))
    if r.returncode != 0:
        print(f"kanban_git: gc failed rc={r.returncode}: {(r.stderr or '').strip()[:200]}",
              file=sys.stderr)
        return 1
    print(f"kanban_git: gc complete (loose {before} -> {_count_loose()})")
    return 0


def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=None)
    ap.add_argument("--boards-root", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("export", "import", "sync", "materialize"):
        s = sub.add_parser(name)
        s.add_argument("--board", default=None)
    sub.choices["import"].add_argument("--apply", action="store_true")
    sub.choices["materialize"].add_argument("--apply", action="store_true")
    sub.add_parser("maintenance")
    sub.add_parser("compact")
    c = sub.add_parser("claim")
    c.add_argument("board")
    c.add_argument("task_id")
    c.add_argument("--node", default=os.environ.get("FLEET_NODE", ""))
    c.add_argument("--ttl", type=int, default=DEFAULT_CLAIM_TTL)
    args = ap.parse_args(argv)

    cfg = load_config()
    repo = Path(os.path.expanduser(args.repo)) if args.repo else cfg["repo"]
    broot = Path(os.path.expanduser(args.boards_root)) if args.boards_root else cfg["boards_root"]

    if args.cmd == "export":
        n = export(repo, broot, args.board)
        print(f"kanban_git: exported {n} changed task file(s) -> {repo}")
        return 0
    if args.cmd == "claim":
        if not args.node:
            print("kanban_git: no node (set FLEET_NODE or --node)", file=sys.stderr)
            return 2
        won = claim(repo, args.board, args.task_id, args.node, args.ttl)
        print("won" if won else "lost")
        return 0 if won else 1
    if args.cmd == "import":
        n = import_status(repo, broot, args.board, apply=args.apply)
        print(f"kanban_git: {n} status change(s){' applied' if args.apply else ' (dry-run)'}")
        return 0
    if args.cmd == "materialize":
        st = materialize(repo, broot, args.board, apply=args.apply)
        print(f"kanban_git: materialize (dry-run)" if not args.apply else "kanban_git: materialize")
        print(f"  boards_created={st['boards_created']} tasks_created={st['tasks_created']} "
              f"healed={st.get('healed',0)} skipped={st['skipped']}")
        return 0
    if args.cmd == "sync":
        n = sync(repo, broot, args.board)
        print(f"kanban_git: synced ({n} changed file(s))")
        return 0
    if args.cmd == "maintenance":
        return maintenance(repo)
    if args.cmd == "compact":
        return compact(repo)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
