#!/usr/bin/env python3
"""control_plane_backup.py — restic backup of the Hermes control-plane bundle.

Runs on the control-plane host (node-f bare metal today, the control-plane VM
later). Live SQLite databases are snapshotted with the SQLite online backup
API, the kanban bare origin is exported as a git bundle, and the whole bundle
is written to a restic repo and copied to every configured replica.

Bundle:
  * consistent SQLite snapshots (manager state.db, bot DBs, per-board kanban DBs)
  * git bundle of ~/hermes-kanban-bare
  * ~/.hermes/keys, config.yaml, cron, bot, kanban, signal-cli data
  * /etc/fips (staged through sudo when its files are root-only),
    ~/.ssh, ~/.config/systemd/user
  * ~/hermes-orchestration (symlinks resolved; .git/.worktrees/node_modules
    excluded), ~/secrets
  * a manifest.json in the staged dir recording resolved symlinks, FIPS
    restore ownership/modes, databases and excludes for the restore runbook

Environment:
  PRIMARY_REPO            restic repo (default: /data/fleet-store/restic)
  REPLICA_REPOS           space-separated replica repos
  CONTROL_PLANE_EXTRA_PATHS      colon-separated extra paths to include
  CONTROL_PLANE_EXTRA_EXCLUDES   colon-separated extra restic exclude patterns
  RESTIC_PASSWORD_FILE    default: ~/.hermes/keys/fleet-store/restic.password if present
  RESTIC_PASSWORD         or set RESTIC_PASSWORD directly

Usage:
  control_plane_backup.py --json [--dry-run] [--replica REPO ...]

Exit codes: 0 ok, 1 failure, 2 usage/config error.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import stat
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

DEFAULT_PRIMARY = "/data/fleet-store/restic"
RETENTION = ["--keep-daily", "7", "--keep-weekly", "4", "--keep-monthly", "6"]
EXCLUDES = [
    "backups",
    "state-snapshots",
    "fleet_lkg",
    "attachments",
    "workspaces",
    ".cache",
    ".git",
    ".worktrees",
    "node_modules",
    "__pycache__",
    "*.pyc",
    "*.tmp",
    # Every SQLite DB is already snapshotted consistently via the online backup
    # API. Live -wal/-shm files are ephemeral and may disappear mid-backup.
    "*.db-shm",
    "*.db-wal",
    "fips.yaml.bak*",
]
RESTORE_FIPS_OWNER = "root:root"
RESTORE_FIPS_MODE = "0600"
REQUIRED_FIPS_FILES = ("fips.key", "fips.yaml")


def snapshot_sqlite(src: Path, dst: Path) -> dict:
    """Write a consistent copy of *src* to *dst* via the SQLite backup API."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src))
    try:
        dst_conn = sqlite3.connect(str(dst))
        try:
            src_conn.backup(dst_conn)
            integrity = dst_conn.execute("PRAGMA quick_check").fetchone()[0]
            tables = dst_conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    if integrity != "ok":
        raise RuntimeError(f"integrity check failed for {src}: {integrity}")
    return {
        "source": str(src),
        "staged": str(dst),
        "tables": tables,
        "bytes": dst.stat().st_size,
    }


def git_bundle(repo: Path, out: Path) -> dict:
    """Export all refs of a git repository as a self-contained bundle."""
    out.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(repo), "bundle", "create", str(out), "--all"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git bundle failed for {repo}: {proc.stderr.strip()}")
    heads = subprocess.run(
        ["git", "bundle", "list-heads", str(out)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip().splitlines()
    return {
        "repo": str(repo),
        "bundle": str(out),
        "refs": len(heads),
        "bytes": out.stat().st_size,
    }


def _db_sources(home: Path) -> list[tuple[Path, Path]]:
    """(source DB, staged relative path) pairs for the control-plane bundle."""
    pairs: list[tuple[Path, Path]] = []
    manager = home / ".hermes/profiles/manager/state.db"
    pairs.append((manager, Path("manager-state.db")))
    bot = home / ".hermes/bot"
    if bot.is_dir():
        for db in sorted(bot.glob("*.db")):
            pairs.append((db, Path("bot") / db.name))
    boards = home / ".hermes/kanban/boards"
    if boards.is_dir():
        for db in sorted(boards.glob("*/kanban.db")):
            pairs.append((db, Path("boards") / db.parent.name / "kanban.db"))
    legacy = home / ".hermes/kanban.db"
    pairs.append((legacy, Path("kanban.db")))
    return pairs


def _static_paths(home: Path, fips_dir: Path) -> list[Path]:
    return [
        home / ".hermes/keys",
        home / ".hermes/config.yaml",
        home / ".hermes/cron",
        home / ".hermes/bot",
        home / ".hermes/kanban",
        home / ".local/share/signal-cli",
        fips_dir,
        home / ".ssh",
        home / ".config/systemd/user",
        home / "hermes-orchestration",
        home / "secrets",
        home / "hermes-kanban-bare",
    ]


def _resolve_paths(candidates: list[Path]) -> tuple[list[Path], dict[str, str]]:
    """Resolve symlinked roots and return (existing paths, symlink map).

    Restic archives a symlink as a link object (only the target string), so a
    symlinked root like ~/hermes-orchestration would otherwise not be backed
    up. The map records original -> resolved so a restore can recreate links.
    """
    included: list[Path] = []
    symlinks: dict[str, str] = {}
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate.exists() and not candidate.is_symlink():
            continue
        original = str(candidate)
        if candidate.is_symlink():
            target = candidate.resolve()
            if not target.exists():
                continue
            symlinks[original] = str(target)
            resolved = target
        else:
            resolved = candidate.resolve()
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        included.append(resolved)
    return included, symlinks


def _has_unreadable(path: Path) -> bool:
    """True if *path* is a file/dir we cannot read (e.g. root-only FIPS keys)."""
    if not path.exists():
        return False
    if path.is_file():
        return not os.access(path, os.R_OK)
    if not os.access(path, os.R_OK | os.X_OK):
        return True
    for root, dirs, files in os.walk(path):
        for name in [*dirs, *files]:
            p = Path(root) / name
            if p.is_file() and not os.access(p, os.R_OK):
                return True
            if p.is_dir() and not os.access(p, os.R_OK | os.X_OK):
                return True
    return False


# The only source the privileged staging step may copy. Never read an
# allowlist from the invoking process environment: that would let a caller
# point `sudo -n cp -a` at arbitrary root-readable files.
DEFAULT_FIPS_SOURCES = ("/etc/fips",)


def _canonical_dir(path: Path, what: str) -> Path:
    """Return the real path of *path*, refusing traversal and symlinks."""
    p = Path(path)
    if not p.is_absolute() or ".." in p.parts:
        raise RuntimeError(f"refusing non-canonical {what}: {p}")
    if p.is_symlink():
        raise RuntimeError(f"refusing symlinked {what}: {p}")
    if not p.is_dir():
        raise RuntimeError(f"{what} is not a directory: {p}")
    return Path(os.path.realpath(p))


def stage_fips_via_sudo(
    fips_dir: Path,
    dest: Path,
    *,
    staging_root: Path | None = None,
    allowed_sources: tuple[Path, ...] | None = None,
) -> dict:
    """Copy root-only /etc/fips into a user-owned staging directory via sudo.

    Only the active FIPS files are kept; *.bak copies are stripped. Staged
    files are chowned to the backup user (mode 600/700) so restic can read
    them. The manifest records that a restore must install them back as
    root:root 0600 under /etc/fips.

    Because this runs privileged commands, the source must be an allowlisted,
    canonical directory (no symlink, no `..`) and the destination must resolve
    inside *staging_root* (default: the destination's parent). Both checks run
    before sudo is invoked.
    """
    src = _canonical_dir(fips_dir, "fips source")
    allowed = tuple(
        os.path.realpath(Path(p))
        for p in (allowed_sources if allowed_sources is not None else DEFAULT_FIPS_SOURCES)
    )
    if str(src) not in allowed:
        raise RuntimeError(
            f"refusing to stage {src}: not in allowlist {list(allowed)}"
        )

    root = Path(staging_root).expanduser() if staging_root is not None else Path(dest).parent
    root.mkdir(parents=True, exist_ok=True)
    root_real = _canonical_dir(root, "staging root")
    dest_path = Path(dest)
    if not dest_path.is_absolute() or ".." in dest_path.parts:
        raise RuntimeError(f"refusing non-canonical staging dest: {dest_path}")
    dest_real = Path(os.path.realpath(dest_path.parent)) / dest_path.name
    if not str(dest_real).startswith(str(root_real) + os.sep):
        raise RuntimeError(
            f"refusing staging dest {dest_real}: outside staging root {root_real}"
        )

    if dest_real.exists():
        shutil.rmtree(dest_real)
    for cmd in (
        ["sudo", "-n", "cp", "-a", "--", str(src), str(dest_real)],
        [
            "sudo",
            "-n",
            "chown",
            "-R",
            "--",
            f"{os.getuid()}:{os.getgid()}",
            str(dest_real),
        ],
    ):
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"{' '.join(cmd[:3])} failed: {proc.stderr.strip()[:400]}"
            )
    dest = dest_real
    os.chmod(dest, 0o700)
    for p in list(dest.rglob("*")):
        if p.is_file() and (p.name.startswith("fips.yaml.bak") or ".bak-" in p.name):
            p.unlink(missing_ok=True)
            continue
        if p.is_dir():
            os.chmod(p, 0o700)
        elif p.is_file():
            os.chmod(p, 0o600)
    files = sorted(str(p.relative_to(dest)) for p in dest.rglob("*") if p.is_file())
    return {
        "source": str(fips_dir),
        "staged": str(dest),
        "staged_via_sudo": True,
        "files": files,
        "restore_owner": RESTORE_FIPS_OWNER,
        "restore_path": str(fips_dir),
        "restore_mode": RESTORE_FIPS_MODE,
    }


def _restic_env() -> dict:
    env = dict(os.environ)
    if "RESTIC_PASSWORD" not in env and "RESTIC_PASSWORD_FILE" not in env:
        default_pw = Path.home() / ".hermes/keys/fleet-store/restic.password"
        if default_pw.is_file():
            env["RESTIC_PASSWORD_FILE"] = str(default_pw)
    if "RESTIC_FROM_PASSWORD_FILE" not in env and "RESTIC_PASSWORD_FILE" in env:
        env["RESTIC_FROM_PASSWORD_FILE"] = env["RESTIC_PASSWORD_FILE"]
    if "RESTIC_FROM_PASSWORD" not in env and "RESTIC_FROM_PASSWORD_FILE" not in env:
        if "RESTIC_PASSWORD" in env:
            env["RESTIC_FROM_PASSWORD"] = env["RESTIC_PASSWORD"]
    return env


def _run_restic(repo: str, args: list[str], env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["restic", "-r", repo, *args],
        capture_output=True,
        text=True,
        env=env,
    )


def _latest_snapshot(
    repo: str, env: dict, *, host: str | None = None, tag: str | None = None
) -> dict | None:
    args = ["snapshots", "--json"]
    if host:
        args.extend(["--host", host])
    if tag:
        args.extend(["--tag", tag])
    proc = _run_restic(repo, args, env)
    if proc.returncode != 0:
        return None
    try:
        snaps = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return None
    if not snaps:
        return None
    # --latest N is per host/tag group; select the newest of this host's
    # control-plane snapshots so another host's newer time cannot shadow it.
    return sorted(snaps, key=lambda s: s.get("time", ""))[-1]


def _snapshot_from_backup_output(stdout: str) -> dict | None:
    """Return the snapshot this `restic backup --json` run created.

    `restic backup --json` ends with a `{"message_type": "summary",
    "snapshot_id": ...}` line. The id must come from the command that made the
    snapshot: re-querying "newest snapshot for this host/tag" afterwards can
    pick up a concurrent or manual backup and then prune/copy the wrong one.
    """
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            continue
        if doc.get("message_type") == "summary" and doc.get("snapshot_id"):
            return {
                "id": doc["snapshot_id"],
                "short_id": doc["snapshot_id"][:8],
                "tree": None,
            }
    return None


def _find_snapshot(repo: str, env: dict, snapshot_id: str) -> dict | None:
    """Look up one exact snapshot id (never a "newest" query)."""
    proc = _run_restic(repo, ["snapshots", snapshot_id, "--json"], env)
    if proc.returncode != 0:
        return None
    try:
        snaps = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return None
    for snap in snaps:
        if snap.get("id") == snapshot_id or snap.get("short_id") == snapshot_id[:8]:
            return snap
    return None


def _snapshot_by_tree(
    repo: str, env: dict, tree: str | None, *, host: str, tag: str
) -> dict | None:
    """Newest snapshot in `repo` for host+tag whose tree id matches `tree`."""
    if not tree:
        return None
    proc = _run_restic(
        repo, ["snapshots", "--host", host, "--tag", tag, "--json"], env
    )
    if proc.returncode != 0:
        return None
    try:
        snaps = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return None
    matching = [s for s in snaps if s.get("tree") == tree]
    if not matching:
        return None
    return sorted(matching, key=lambda s: s.get("time", ""))[-1]


def _stage_matches_excludes(stage: Path, excludes: list[str]) -> str | None:
    """Return why *stage* would be dropped by restic's exclude patterns.

    A restic `--exclude` pattern without a slash matches the basename of any
    path element, so a staging root under e.g. `backups/` silently loses the
    staged DBs, manifest and FIPS copies. Refuse to run in that case instead of
    producing an unusable snapshot.
    """
    stage_str = str(stage)
    parts = [p for p in Path(stage).parts if p not in ("/", "")]
    for pattern in excludes:
        pat = (pattern or "").rstrip("/")
        if not pat:
            continue
        if "/" not in pat:
            for part in parts:
                if fnmatch.fnmatchcase(part, pat):
                    return (
                        f"staging root {stage} has an element {part!r} matching "
                        f"--exclude {pattern!r}; choose a staging root outside "
                        f"excluded paths"
                    )
        elif fnmatch.fnmatchcase(stage_str, pat) or fnmatch.fnmatchcase(
            stage_str + "/", pat
        ):
            return (
                f"staging root {stage} matches --exclude {pattern!r}; choose a "
                f"staging root outside excluded paths"
            )
    return None


def _required_staged_paths(
    stage: Path, summary: dict, fips_dir: Path | None = None
) -> list[Path]:
    """Artifacts whose absence makes the snapshot useless for a restore."""
    required = [stage / "manifest.json"]
    for db in summary.get("staged_databases") or []:
        required.append(stage / "db" / str(db.get("staged")))
    required.append(stage / "db" / "kanban-bare.bundle")
    fips = stage / "fips"
    names = list((summary.get("fips") or {}).get("files") or [])
    if fips.is_dir():
        required.extend(fips / name for name in names)
    elif fips_dir is not None and names:
        required.extend(fips_dir / name for name in names)
    return required


def _verify_snapshot_contents(
    repo: str,
    env: dict,
    snapshot_id: str,
    stage: Path,
    summary: dict,
    static_paths: list[Path] | None = None,
    fips_dir: Path | None = None,
) -> list[str]:
    """Confirm the snapshot really contains the required staged artifacts.

    Exclusions are user-configurable and match basenames anywhere in the tree,
    so a run can "succeed" while dropping `db/`, `manifest.json` or `fips/`.
    Check the snapshot listing before any retention/copy.
    """
    proc = _run_restic(repo, ["ls", snapshot_id], env)
    if proc.returncode != 0:
        return [f"restic ls {snapshot_id} failed: {_tail(proc.stderr, 400)}"]
    listing = proc.stdout or ""
    problems = []
    for required in [
        *_required_staged_paths(stage, summary, fips_dir), *(static_paths or [])
    ]:
        try:
            rel = "/" + str(required.relative_to(stage))
            expected = rel
        except ValueError:
            # Static absolute paths are stored by restic relative to `/`.
            expected = "/" + str(required).lstrip("/")
        if required.is_dir():
            if f"{expected}/" not in listing:
                problems.append(f"snapshot {snapshot_id} is missing {expected}/")
        elif not any(line.endswith(expected) for line in listing.splitlines()):
            problems.append(f"snapshot {snapshot_id} is missing {expected}")
    return problems


def _tail(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text[-limit:]


def run(args: argparse.Namespace) -> int:
    started = time.time()
    home = Path(args.home).expanduser().resolve()
    fips_dir = Path(args.fips_dir).expanduser()
    staging_root = Path(args.staging_root).expanduser()
    log_path = Path(args.log).expanduser()
    log_lines: list[str] = []

    def log(msg: str) -> None:
        line = f"[{time.strftime('%Y-%m-%dT%H:%M:%S%z')}] {msg}"
        log_lines.append(line)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    env = _restic_env()
    host = args.host or socket.gethostname()
    primary = args.primary
    replicas = list(args.replica or [])

    extra_paths = [
        Path(p).expanduser()
        for p in (args.extra_path or os.environ.get("CONTROL_PLANE_EXTRA_PATHS", "").split(":"))
        if p
    ]
    extra_excludes = [
        p
        for p in (args.exclude or os.environ.get("CONTROL_PLANE_EXTRA_EXCLUDES", "").split(":"))
        if p
    ]
    excludes = [*EXCLUDES, *extra_excludes]

    db_pairs = [(src, rel) for src, rel in _db_sources(home) if src.is_file()]
    fips_needs_sudo = bool(fips_dir.exists() and _has_unreadable(fips_dir))
    candidates = _static_paths(home, fips_dir)
    if fips_needs_sudo:
        candidates = [p for p in candidates if p != fips_dir]
    candidates.extend(extra_paths)
    static_paths, symlinks = _resolve_paths(candidates)
    kanban_repo = home / "hermes-kanban-bare"

    fips_static_files = []
    if not fips_needs_sudo and fips_dir.is_dir():
        fips_static_files = sorted(
            str(q.relative_to(fips_dir))
            for q in fips_dir.rglob("*")
            if q.is_file()
            and not (q.name.startswith("fips.yaml.bak") or ".bak-" in q.name)
        )

    summary: dict = {
        "ok": False,
        "dry_run": bool(args.dry_run),
        "host": host,
        "primary": primary,
        "replicas": {},
        "snapshot_id": None,
        "planned_databases": [str(s) for s, _ in db_pairs],
        "planned_paths": [str(p) for p in static_paths]
        + ([str(fips_dir)] if fips_needs_sudo else []),
        "symlinks": symlinks,
        "fips": {
            "source": str(fips_dir),
            "staged_via_sudo": fips_needs_sudo,
            "files": fips_static_files,
            "restore_owner": RESTORE_FIPS_OWNER,
            "restore_mode": RESTORE_FIPS_MODE,
        },
        "staged_databases": [],
        "kanban_bundle": None,
        "warnings": [],
        "errors": [],
        "duration_s": 0.0,
    }

    # /etc/fips is part of the control plane, not an optional extra: a bundle
    # without it cannot restore the node identity. Fail instead of skipping.
    if not fips_dir.is_dir():
        summary["errors"].append(
            f"FIPS dir {fips_dir} is missing; the control-plane bundle requires it"
        )
    else:
        missing_fips = []
        for name in REQUIRED_FIPS_FILES:
            candidate = fips_dir / name
            if candidate.is_symlink():
                summary["errors"].append(
                    f"FIPS file {candidate} is a symlink; required FIPS files must "
                    "be regular files"
                )
            elif not candidate.is_file():
                missing_fips.append(name)
            elif not fips_needs_sudo and stat.S_IMODE(candidate.lstat().st_mode) != 0o600:
                summary["errors"].append(
                    f"FIPS file {candidate} has mode "
                    f"{oct(stat.S_IMODE(candidate.lstat().st_mode))}; required "
                    "FIPS files must be mode 0600"
                )
        if missing_fips:
            summary["errors"].append(
                f"FIPS dir {fips_dir} is missing required files: "
                + ", ".join(missing_fips)
            )

    if args.dry_run:
        if not static_paths and not db_pairs:
            summary["errors"].append("no control-plane paths found")
            return _finish(summary, args, started, log)
        if not replicas:
            summary["warnings"].append("no replica repos configured")
        summary["ok"] = not summary["errors"]
        return _finish(summary, args, started, log)

    if not primary:
        summary["errors"].append("no primary repo configured")
        return _finish(summary, args, started, log)
    if summary["errors"]:
        return _finish(summary, args, started, log)
    if not static_paths and not db_pairs:
        summary["errors"].append("no control-plane paths found")
        return _finish(summary, args, started, log)
    if not replicas:
        summary["warnings"].append("no replica repos configured")
    if shutil.which("restic") is None:
        summary["errors"].append("restic not found in PATH")
        return _finish(summary, args, started, log)

    stage_problem = _stage_matches_excludes(staging_root, excludes)
    if stage_problem:
        summary["errors"].append(stage_problem)
        log(f"run aborted: {stage_problem}")
        return _finish(summary, args, started, log)

    staging_root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="control-plane-", dir=str(staging_root)))
    db_stage = stage / "db"
    log(f"run start host={host} primary={primary} replicas={len(replicas)}")

    try:
        # 1. Consistent SQLite snapshots.
        for src, rel in db_pairs:
            try:
                info = snapshot_sqlite(src, db_stage / rel)
                info["source"] = str(src)
                info["staged"] = str(rel)
                summary["staged_databases"].append(info)
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"sqlite snapshot failed for {src}: {exc}")
                log(f"sqlite snapshot FAILED {src}: {exc}")
        if summary["errors"]:
            return _finish(summary, args, started, log, stage=stage)

        # 2. Kanban origin as a git bundle. Required: the restore drill fails
        #    without a bundle with refs, so a missing/failed bundle must fail
        #    the backup before retention/copy, not be a warning.
        if not kanban_repo.is_dir():
            summary["errors"].append(f"kanban repo not found: {kanban_repo}")
            log(f"kanban bundle FAILED: repo not found: {kanban_repo}")
        else:
            try:
                info = git_bundle(kanban_repo, db_stage / "kanban-bare.bundle")
                summary["kanban_bundle"] = info
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"kanban bundle failed: {exc}")
                log(f"kanban bundle FAILED: {exc}")
        if summary["errors"]:
            return _finish(summary, args, started, log, stage=stage)

        # 2b. Stage root-only /etc/fips through sudo (user-owned copy).
        if fips_needs_sudo:
            try:
                summary["fips"] = stage_fips_via_sudo(
                    fips_dir, stage / "fips", staging_root=staging_root
                )
                staged_files = set(summary["fips"].get("files") or [])
                missing_staged = [
                    name for name in REQUIRED_FIPS_FILES if name not in staged_files
                ]
                if missing_staged:
                    raise RuntimeError(
                        "staged FIPS copy is missing required files: "
                        + ", ".join(missing_staged)
                    )
                for name in REQUIRED_FIPS_FILES:
                    sp = stage / "fips" / name
                    if sp.is_symlink() or not sp.is_file():
                        raise RuntimeError(
                            f"staged FIPS file {name} is not a regular file "
                            "(symlinks are not accepted)"
                        )
                log(f"fips staged via sudo: {fips_dir} -> {stage / 'fips'}")
            except Exception as exc:  # noqa: BLE001
                summary["errors"].append(f"fips staging failed: {exc}")
                log(f"fips staging FAILED: {exc}")
                return _finish(summary, args, started, log, stage=stage)

        # 2c. Manifest for the restore runbook (symlinks, FIPS handling, DBs).
        manifest = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "host": host,
            "home": str(home),
            "bundle": "control-plane",
            "stage_dir": stage.name,
            "staging_root": str(stage.parent),
            "symlinks": symlinks,
            "databases": [
                {"source": d["source"], "staged": d["staged"]}
                for d in summary["staged_databases"]
            ],
            "fips": summary["fips"],
            "kanban_bundle": summary["kanban_bundle"],
            "includes": [str(p) for p in static_paths],
            "excludes": excludes,
        }
        (stage / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n"
        )

        # 3. Back up stage + static paths. Restic deduplicates the stage DBs
        #    against the live files, so including both is cheap.
        backup_args = [
            "backup",
            "--host",
            host,
            "--tag",
            "control-plane",
            "--tag",
            "fleet-critical",
            "--exclude-caches",
            "--json",
        ]
        for pattern in excludes:
            backup_args.extend(["--exclude", pattern])
        backup_args.extend([str(stage), *[str(p) for p in static_paths]])

        proc = _run_restic(primary, backup_args, env)
        if proc.returncode != 0:
            summary["errors"].append(f"restic backup failed: {_tail(proc.stderr)}")
            log(f"backup FAILED -> {primary}: {_tail(proc.stderr)}")
            return _finish(summary, args, started, log, stage=stage)

        backup_snap = _snapshot_from_backup_output(proc.stdout)
        primary_snap = None
        if backup_snap:
            # Authoritative: the id emitted by *this* backup command, so a
            # concurrent same-host backup cannot be pruned/copied/reported.
            primary_snap = _find_snapshot(primary, env, backup_snap["id"])
            if primary_snap is None:
                summary["errors"].append(
                    "restic backup reported snapshot "
                    f"{backup_snap['id']} but it is not in {primary}; refusing "
                    "retention/copy"
                )
                log(f"backup FAILED: snapshot {backup_snap['id']} not found after backup")
                return _finish(summary, args, started, log, stage=stage)
        else:
            # No id from the command itself means we cannot prove which
            # snapshot this run created; never fall back to "newest".
            summary["errors"].append(
                "restic backup output had no snapshot summary; refusing to "
                "prune/copy an unverified snapshot"
            )
            log("backup FAILED: no snapshot summary in restic backup output")
            return _finish(summary, args, started, log, stage=stage)
        snapshot_id = primary_snap.get("short_id") if primary_snap else None
        if not snapshot_id:
            summary["errors"].append("restic backup succeeded but no snapshot found")
            return _finish(summary, args, started, log, stage=stage)
        summary["snapshot_id"] = snapshot_id
        log(f"backup ok primary={primary} snapshot={snapshot_id}")

        missing = _verify_snapshot_contents(
            primary, env, primary_snap["id"], stage, summary, static_paths, fips_dir
        )
        if missing:
            summary["errors"].extend(missing)
            log("backup FAILED snapshot verification: " + "; ".join(missing[:5]))
            return _finish(summary, args, started, log, stage=stage)
        summary["snapshot_verified"] = True

        # 4. Retention on the primary. Scope forget to this host's control-plane
        #    snapshots: the primary repo is shared with other fleet backups
        #    (e.g. node-a's fleet-critical snapshots) which must not be pruned.
        if not args.no_prune:
            proc = _run_restic(
                primary,
                ["forget", "--host", host, "--tag", "control-plane", *RETENTION, "--prune"],
                env,
            )
            if proc.returncode != 0:
                summary["warnings"].append(
                    f"primary prune failed: {_tail(proc.stderr, 400)}"
                )
                log(f"primary prune WARN: {_tail(proc.stderr, 400)}")

        # 5. Replicas: copy only this snapshot (not other hosts' snapshots in a
        #    shared primary repo), then prune this host's control-plane snapshots.
        snapshot_full_id = primary_snap.get("id") or snapshot_id
        for replica in replicas:
            entry = {"ok": False, "snapshot_id": None}
            proc = _run_restic(
                replica, ["copy", "--from-repo", primary, snapshot_full_id], env
            )
            if proc.returncode != 0:
                entry["error"] = _tail(proc.stderr, 400)
                summary["replicas"][replica] = entry
                summary["errors"].append(f"replica copy failed -> {replica}: {entry['error']}")
                log(f"copy FAILED -> {replica}: {entry['error']}")
                continue
            # `restic copy` rewrites the snapshot (new id) but the tree id is
            # content-addressed and must match the primary snapshot's tree.
            # Select by tree, not "newest": a concurrent run may have added a
            # newer snapshot to the replica since our copy.
            primary_tree = primary_snap.get("tree") if primary_snap else None
            replica_snap = _snapshot_by_tree(
                replica, env, primary_tree, host=host, tag="control-plane"
            )
            if replica_snap is None:
                replica_snap = _latest_snapshot(replica, env, host=host, tag="control-plane")
            replica_id = replica_snap.get("short_id") if replica_snap else None
            entry["snapshot_id"] = replica_id
            replica_tree = replica_snap.get("tree") if replica_snap else None
            if not replica_id or replica_tree != primary_tree:
                entry["error"] = (
                    f"replica snapshot tree {replica_tree!r} != primary {primary_tree!r}"
                )
                summary["replicas"][replica] = entry
                summary["errors"].append(entry["error"])
                log(f"copy WARN -> {replica}: {entry['error']}")
                continue
            entry["tree"] = replica_tree
            if not args.no_prune:
                proc = _run_restic(
                    replica,
                    ["forget", "--host", host, "--tag", "control-plane", *RETENTION, "--prune"],
                    env,
                )
                if proc.returncode != 0:
                    summary["warnings"].append(
                        f"replica prune failed -> {replica}: {_tail(proc.stderr, 400)}"
                    )
            entry["ok"] = True
            summary["replicas"][replica] = entry
            log(f"copy+prune ok -> {replica} snapshot={replica_id}")

        summary["ok"] = not summary["errors"]
        return _finish(summary, args, started, log, stage=stage)
    except Exception as exc:  # noqa: BLE001
        summary["errors"].append(f"unexpected backup failure: {exc}")
        log(f"unexpected backup failure: {exc}")
        return _finish(summary, args, started, log, stage=stage)


def _finish(
    summary: dict,
    args: argparse.Namespace,
    started: float,
    log,
    *,
    stage: Path | None = None,
) -> int:
    summary["duration_s"] = round(time.time() - started, 3)
    if stage is not None and stage.exists():
        # Keep the staged snapshots on failure for inspection; clean up on
        # success unless --keep-staging was requested.
        if not args.keep_staging and summary["ok"] and not args.dry_run:
            shutil.rmtree(stage, ignore_errors=True)
        else:
            summary.setdefault("staging_dir", str(stage))
            if not args.keep_staging:
                log(f"staging kept for inspection: {stage}")
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        status = "OK" if summary["ok"] else "FAILED"
        print(f"control-plane backup {status} snapshot={summary['snapshot_id']}")
        for err in summary["errors"]:
            print(f"  error: {err}", file=sys.stderr)
        for warn in summary["warnings"]:
            print(f"  warning: {warn}", file=sys.stderr)
    return 0 if summary["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--home", default=str(Path.home()), help="home directory to back up")
    p.add_argument("--host", default=None, help="restic snapshot host label")
    p.add_argument(
        "--fips-dir",
        default=os.environ.get("CONTROL_PLANE_FIPS_DIR", "/etc/fips"),
        help="FIPS config directory",
    )
    p.add_argument(
        "--staging-root",
        default=None,
        help="directory for temporary staged snapshots (default: <home>/.hermes/control-plane-stage)",
    )
    p.add_argument(
        "--primary",
        default=os.environ.get("PRIMARY_REPO", DEFAULT_PRIMARY),
        help="primary restic repo",
    )
    p.add_argument(
        "--replica",
        action="append",
        default=None,
        help="replica restic repo (repeatable; overrides REPLICA_REPOS)",
    )
    p.add_argument(
        "--extra-path",
        action="append",
        default=None,
        help="extra path to include (repeatable; overrides CONTROL_PLANE_EXTRA_PATHS)",
    )
    p.add_argument(
        "--exclude",
        action="append",
        default=None,
        help="extra restic exclude pattern (repeatable; overrides CONTROL_PLANE_EXTRA_EXCLUDES)",
    )
    p.add_argument(
        "--log",
        default=None,
        help="log file (default: <home>/.hermes/profiles/manager/logs/control-plane-backup.log)",
    )
    p.add_argument("--no-prune", action="store_true", help="skip forget/prune")
    p.add_argument("--keep-staging", action="store_true", help="keep staged snapshots")
    p.add_argument("--dry-run", action="store_true", help="show what would be backed up")
    p.add_argument("--json", action="store_true", help="print a JSON summary")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    home = Path(args.home).expanduser()
    if args.staging_root is None:
        # Must not live under a path component named "backups": restic's
        # --exclude backups would silently drop the entire staging directory.
        args.staging_root = str(home / ".hermes/control-plane-stage")
    if args.log is None:
        args.log = str(home / ".hermes/profiles/manager/logs/control-plane-backup.log")
    if args.replica is None:
        env_replicas = os.environ.get("REPLICA_REPOS", "").split()
        args.replica = env_replicas
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
