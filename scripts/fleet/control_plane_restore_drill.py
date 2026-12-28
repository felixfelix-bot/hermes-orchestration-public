#!/usr/bin/env python3
"""control_plane_restore_drill.py — restore + verify the control-plane backup.

Restores the newest `control-plane` tagged restic snapshot for the requested
host (default: current hostname) into a scratch directory and checks the
restored bundle:
  * manager/bot/board SQLite snapshots exist and pass PRAGMA quick_check
  * kanban-bare git bundle is present and lists refs
  * the manifest records symlinks + FIPS restore metadata; staged FIPS files
    are present with 0600 modes when staged via sudo
  * keys, ssh, systemd user units and signal-cli data are present

Prints a JSON report (exit 0 = drill passed). An automatically created scratch
restore is removed after the drill unless --keep-restored is given. A
caller-supplied --target must not already exist and is never deleted by the
drill.

Usage:
  control_plane_restore_drill.py --repo /path/or/sftp:... [--host node-f] --json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def _load_backup_module():
    """Load the sibling backup module by path (deployed name has a hyphen)."""
    here = Path(__file__).resolve().parent
    for name in ("control_plane_backup.py", "control-plane-backup.py"):
        path = here / name
        if path.is_file():
            spec = importlib.util.spec_from_file_location("control_plane_backup", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    raise ImportError(f"control_plane_backup.py not found next to {__file__}")


cpb = _load_backup_module()


def _fips_file_problem(path: Path) -> str | None:
    """Return why *path* is not an acceptable restored FIPS file, or None.

    Uses lstat so a symlink in the snapshot is never followed: restic restores
    symlinks as links, which could point at the live filesystem outside the
    restore target.
    """
    try:
        st = path.lstat()
    except OSError:
        return "missing"
    if stat.S_ISLNK(st.st_mode):
        return "is a symlink"
    if not stat.S_ISREG(st.st_mode):
        return "is not a regular file"
    if stat.S_IMODE(st.st_mode) != 0o600:
        return f"mode {oct(stat.S_IMODE(st.st_mode))}"
    return None


def _latest_control_plane_snapshot(repo: str, env: dict, host: str) -> dict | None:
    return cpb._latest_snapshot(repo, env, host=host, tag="control-plane")


def run(args: argparse.Namespace) -> int:
    started = time.time()
    env = cpb._restic_env()
    host = args.host or socket.gethostname()
    report: dict = {
        "ok": False,
        "repo": args.repo,
        "host": host,
        "snapshot_id": None,
        "target": None,
        "duration_s": 0.0,
        "checks": [],
        "errors": [],
        "warnings": [],
    }

    def check(name: str, ok: bool, detail: str = "") -> None:
        report["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            report["errors"].append(f"{name}: {detail}" if detail else name)

    # A caller-supplied target must not already exist: the drill restores and
    # may hold large files there, and must never delete someone else's data.
    if args.target:
        caller_target = Path(args.target)
        if caller_target.exists():
            report["errors"].append(
                f"--target exists; refusing to reuse or delete: {caller_target}"
            )
            return _finish(report, args, started, None)

    if shutil.which("restic") is None:
        report["errors"].append("restic not found in PATH")
        return _finish(report, args, started, None)

    snap = _latest_control_plane_snapshot(args.repo, env, host)
    if not snap:
        report["errors"].append(
            f"no control-plane snapshot found for host {host}"
        )
        return _finish(report, args, started, None)
    report["snapshot_id"] = snap.get("short_id")

    auto_target = not args.target
    try:
        if args.target:
            target = Path(args.target)
            target.mkdir(parents=True, exist_ok=False)
        else:
            target = Path(
                tempfile.mkdtemp(prefix="control-plane-drill-", dir=args.tmp_root)
            )
    except OSError as exc:
        report["errors"].append(f"cannot create restore target: {exc}")
        return _finish(report, args, started, None)
    report["target"] = str(target)
    proc = cpb._run_restic(
        args.repo, ["restore", snap["short_id"], "--target", str(target)], env
    )
    check("restic restore", proc.returncode == 0, cpb._tail(proc.stderr, 400))
    if proc.returncode != 0:
        return _finish(report, args, started, target, cleanup_target=auto_target)

    # Find the restored manifest. Only the stage directory created by the
    # backup (`control-plane-*`) is a candidate; a control-plane bundle file
    # inside an included static/extra path must not be mistaken for it.
    candidates = []
    for candidate in target.rglob("manifest.json"):
        if not candidate.parent.name.startswith("control-plane-"):
            continue
        try:
            data = json.loads(candidate.read_text())
        except Exception:  # noqa: BLE001
            continue
        if isinstance(data, dict) and data.get("bundle") == "control-plane":
            candidates.append((candidate, data))
    check("manifest unique", len(candidates) == 1,
          f"{len(candidates)} control-plane manifest candidates")
    if len(candidates) != 1:
        return _finish(report, args, started, target, cleanup_target=auto_target)
    manifest_path, manifest = candidates[0]
    stage = manifest_path.parent
    check("manifest stage dir matches restored path",
          manifest.get("stage_dir") == stage.name,
          f"manifest={manifest.get('stage_dir')!r} restored={stage.name!r}")
    check("manifest host recorded", bool(manifest.get("host")), str(manifest.get("host")))
    check("manifest host matches requested host",
          manifest.get("host") == host,
          f"manifest={manifest.get('host')!r} requested={host!r}")
    check("manifest databases recorded", bool(manifest.get("databases")),
          f"{len(manifest.get('databases') or [])} DBs")

    # SQLite snapshots: every staged DB must restore and pass quick_check.
    db_failures = []
    for entry in manifest.get("databases") or []:
        rel = entry.get("staged") or ""
        restored = stage / "db" / rel
        if not restored.is_file():
            db_failures.append(f"{rel}: missing")
            continue
        try:
            conn = sqlite3.connect(f"file:{restored}?mode=ro", uri=True)
            try:
                result = conn.execute("PRAGMA quick_check").fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001
            db_failures.append(f"{rel}: {exc}")
            continue
        if result != "ok":
            db_failures.append(f"{rel}: quick_check={result}")
    check("sqlite snapshots integrity", not db_failures,
          f"{len(manifest.get('databases') or [])} ok" if not db_failures else "; ".join(db_failures[:5]))

    # Kanban git bundle.
    bundle = stage / "db" / "kanban-bare.bundle"
    bundle_heads = 0
    if bundle.is_file():
        proc = subprocess.run(
            ["git", "bundle", "list-heads", str(bundle)],
            capture_output=True, text=True,
        )
        if proc.returncode == 0:
            bundle_heads = len([ln for ln in proc.stdout.splitlines() if ln.strip()])
    check("kanban bundle refs", bundle_heads > 0, f"{bundle_heads} refs")

    # FIPS: the payload must be in the snapshot whenever the manifest records
    # a FIPS source; staged copies must additionally be 0600.
    fips = manifest.get("fips") or {}
    fips_src = str(fips.get("source") or "")
    if fips_src:
        names = list(fips.get("files") or [])
        required = list(getattr(cpb, "REQUIRED_FIPS_FILES", ("fips.key", "fips.yaml")))
        missing_names = [n for n in required if n not in names]
        check("fips required files recorded", not missing_names,
              f"required={required} missing={missing_names}")
        if not names:
            check("fips payload recorded", False, "manifest fips.files is empty")
            names = []
        if fips.get("staged_via_sudo"):
            fips_dir = stage / "fips"
            label = "fips staged files"
        else:
            # Included statically: restore keeps the original absolute path.
            fips_dir = target / fips_src.lstrip("/")
            label = "fips files restored"
        bad = []
        for name in names:
            problem = _fips_file_problem(fips_dir / name)
            if problem:
                bad.append(f"{name}: {problem}")
        if names:
            check(label, not bad, "regular 0600" if not bad else "; ".join(bad))
    else:
        check("manifest records fips source", False, "manifest has no fips.source")
    check("fips restore metadata",
          fips.get("restore_owner") == "root:root"
          and fips.get("restore_mode") == "0600",
          f"{fips.get('restore_owner')} {fips.get('restore_mode')}")

    # Identity / config paths under the recorded home.
    home = Path(manifest.get("home") or "")
    restored_home = target / str(home).lstrip("/")

    def _path_ok(p: Path, want_nonempty: bool) -> bool:
        try:
            if not p.exists():
                return False
            if p.is_dir():
                return (not want_nonempty) or any(p.iterdir())
            return (not want_nonempty) or p.stat().st_size > 0
        except OSError:
            return False

    for rel, want_nonempty in (
        (".hermes/keys", True),
        (".hermes/config.yaml", False),
        (".ssh", True),
        (".config/systemd/user", True),
        (".local/share/signal-cli", True),
    ):
        p = restored_home / rel
        check(f"restored {rel}", _path_ok(p, want_nonempty), str(p))

    # Symlinks recorded in the manifest must point at restored targets.
    symlinks = manifest.get("symlinks") or {}
    bad_links = []
    for original, resolved in symlinks.items():
        rp = target / str(resolved).lstrip("/")
        if not rp.exists():
            bad_links.append(f"{original} -> {resolved}: target missing")
    check("symlink targets restored", not bad_links,
          f"{len(symlinks)} links" if not bad_links else "; ".join(bad_links[:5]))

    report["ok"] = not report["errors"]
    return _finish(report, args, started, target, cleanup_target=auto_target)


def _finish(
    report: dict,
    args: argparse.Namespace,
    started: float,
    target: Path | None,
    *,
    cleanup_target: bool = False,
) -> int:
    report["duration_s"] = round(time.time() - started, 3)
    if cleanup_target and target is not None and target.exists() and not args.keep_restored:
        shutil.rmtree(target, ignore_errors=True)
        report["target_removed"] = True
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(f"control-plane restore drill {status} snapshot={report['snapshot_id']}")
        for err in report["errors"]:
            print(f"  error: {err}", file=sys.stderr)
    return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", required=True, help="restic repo to restore from")
    p.add_argument(
        "--host",
        default=None,
        help="restic snapshot host label to restore (default: current hostname)",
    )
    p.add_argument(
        "--target",
        default=None,
        help="new, non-existent restore directory (never deleted by the drill)",
    )
    p.add_argument("--tmp-root", default=None, help="parent dir for the scratch restore")
    p.add_argument("--keep-restored", action="store_true", help="keep the restored tree")
    p.add_argument("--json", action="store_true", help="print a JSON report")
    return p


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
