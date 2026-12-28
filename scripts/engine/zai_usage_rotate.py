#!/usr/bin/env python3
"""zai_usage_rotate.py — rotate the z.ai usage DB before it gets unwieldy.

WHY THIS EXISTS
---------------
`~/.hermes/bot/zai_usage.db` is the fleet's usage ledger. It only grows, and it
reaches ~560 MB on the authoritative node (CobradorWave). We want history kept
in the git repo, but committing a file that is still being written means
re-committing the same ~0.5 GB blob on every commit — unusable in git.

OPERATOR'S RULE (2026-10-14)
----------------------------
"start a new DB that continues where the last DB left off every time our DB hits
1 GB in size ... only commit our database file to the repo ... after it hits the
1GB limit and once it is no longer being edited."

So rotation happens in two strictly separated phases:

  PHASE 1 (on the recorder, unprivileged): the ACTIVE db has crossed the
  threshold. We create the NEXT db, carrying forward the current sequence state
  (via SQLite's own backup API, which is transactionally consistent while the
  recorder keeps writing) and then mark the old db CLOSED by renaming it out of
  the way — `zai_usage.<stamp>.db` — and repointing the live name at the new
  file. The recorder never notices: the live path stays the live path.

  PHASE 2 (publish, once, never again): the closed db is compressed
  (gzip, zlib level 9) and committed to the repo exactly ONCE. A sidecar
  `.sha256` + a `MANIFEST.json` record it so a re-run can (a) prove it already
  published and (b) never re-commit the same blob.

INDIRECTION
-----------
There are ~105 hardcoded `zai_usage.db` references across the bot. Rather than
edit them all (and miss one), the live filename BECOMES a symlink to the active
rotation. Readers that open `zai_usage.db` follow the symlink transparently;
writers too (SQLite resolves the symlink at open). A single `os.replace` of the
symlink switches generations atomically.

Nothing here is destructive: a rotation only ever CREATES a file and flips a
symlink. The closed db is never deleted until the operator says so.

Usage:
    zai_usage_rotate.py status                 # sizes + which check is due
    zai_usage_rotate.py rotate                 # phase 1, if threshold crossed
    zai_usage_rotate.py publish                # phase 2, commit a closed db once
    zai_usage_rotate.py --help
"""

from __future__ import annotations

import argparse
import fcntl
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = Path.home() / ".hermes" / "bot" / "zai_usage.db"
# Threshold the operator asked for. The point is to keep the ACTIVE file well
# under this so a stray copy/backup never becomes a multi-GB problem.
DEFAULT_LIMIT = 1_000_000_000        # 1 GB, decimal (matches "1 GB" as stated)
ARCHIVE_DIRNAME = "zai_usage_archive"


def live_path(db: Path) -> Path:
    """The real file behind the live name (follows our own symlink)."""
    return db.resolve() if db.is_symlink() else db


def _db_bytes(db: Path) -> int:
    """Size of the live db INCLUDING its WAL, which is where the bytes are."""
    real = live_path(db)
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(real) + suffix)
        try:
            total += p.stat().st_size
        except OSError:
            pass
    return total


def rotation_due(db: Path, limit: int) -> bool:
    """Has the live db crossed the threshold? Measured on real bytes."""
    return _db_bytes(db) >= limit


ROTATE_LOCK_TIMEOUT = 120.0


@contextmanager
def rotation_lock(db: Path, timeout: float = ROTATE_LOCK_TIMEOUT):
    """Serialise the WHOLE rotate/publish sequence with an exclusive flock.

    The reviewer was explicit and correct: unique file names cannot serialise the
    old-file move, the live-link switch, or the manifest update, so a lock is
    still required. Two concurrent rotations could otherwise race on the move or
    the link flip, and two publishers could both load the manifest, both pack the
    same closed db, and each append based on stale state — losing an entry.

    flock is advisory and released automatically when the fd closes (including on
    crash), which is exactly the property we want: a killed process cannot leave
    the lock held.
    """
    lock_path = db.with_name("zai_usage_rotate.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RotationError(
                        f"zai_usage_rotate: another rotation holds {lock_path} "
                        f"(waited {timeout:.0f}s); refusing to run concurrently")
                time.sleep(0.25)
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
    finally:
        os.close(fd)


def _rm(path: Path) -> bool:
    """Removal that REPORTS failure. True if the path is now absent."""
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError as e:
        print(f"zai_usage_rotate: could not remove {path}: {e}", file=sys.stderr)
        return False


def _stamp() -> str:
    """Unique enought that two rotations in the same second cannot collide.

    The reviewer's HIGH: a bare `%Y%m%dT%H%M%SZ` is only second-granular, so a
    retry or a concurrent rotation could pick the same `closed`/`fresh`/temp
    names and (worst case) make `backup()`s source and destination the same file,
    or overwrite a previously closed generation. Monotonic ns + random suffix
    removes that class of collision by construction.
    """
    import secrets
    return (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            + f"-{time.monotonic_ns() % 10**9:09d}-{secrets.token_hex(3)}")


class RotationError(SystemExit):
    """A rotation could not be completed; the PREVIOUS generation is intact."""


def _fsync_dir(path: Path, strict: bool = False) -> None:
    """Directory fsync so a rename/link survives a power cut.

    A failure here is REPORTED, not swallowed (reviewer MEDIUM): silently
    continuing would let the tool claim a durability it did not achieve. Some
    filesystems legitimately refuse to fsync a directory, so the default is to
    warn loudly and continue; `strict=True` turns it into a hard error for
    callers that require the guarantee.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        if strict:
            raise RotationError(f"zai_usage_rotate: could not fsync {path}: {e}") from e
        print(f"zai_usage_rotate: warning: could not fsync {path} ({e}); "
              f"durability of the last rename is not guaranteed", file=sys.stderr)


def rotate(db: Path, limit: int, dry_run: bool = False,
           lock_timeout: float = ROTATE_LOCK_TIMEOUT) -> "Path | None":
    """PHASE 1 — close the active db and start the next one.

    Returns the path of the CLOSED db, or None when nothing was due. Never
    deletes anything: the closed file is preserved for publication.
    """
    if not rotation_due(db, limit):
        return None
    # Serialise the whole sequence: unique names cannot serialise the old-file
    # move, the link flip and the manifest update (reviewer MEDIUM), and two
    # concurrent rotations could otherwise race on all three.
    if dry_run:
        real = live_path(db)
        stamp = _stamp()
        print(f"[dry-run] would close {real} -> zai_usage.closed.{stamp}.db "
              f"and start zai_usage.active.{stamp}.db")
        return real.with_name(f"zai_usage.closed.{stamp}.db")
    with rotation_lock(db, timeout=lock_timeout):
        return _rotate_locked(db)


def _rotate_locked(db: Path) -> Path:
    real = live_path(db)
    if not real.is_file():
        raise SystemExit(f"zai_usage_rotate: {db} is not a file")

    stamp = _stamp()
    closed = real.with_name(f"zai_usage.closed.{stamp}.db")
    fresh = real.with_name(f"zai_usage.active.{stamp}.db")

    # TMP FILES FIRST, fsync'd, so a partial write is never mistaken for real
    # output (the reviewer's HIGH on disk-full handling).
    tmp_fresh = fresh.with_name(f".{fresh.name}.tmp")

    # 1. Build the NEXT db with SQLite's own backup API. That is consistent even
    #    while the recorder is mid-write, and it carries the schema AND every
    #    already-committed row — the new db continues where the last one left off.
    try:
        src = sqlite3.connect(f"file:{real}?mode=ro", uri=True, timeout=30)
        try:
            dst = sqlite3.connect(str(tmp_fresh), timeout=30)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()

        # verify the copy is a real database before it can become live
        chk = sqlite3.connect(f"file:{tmp_fresh}?mode=ro", uri=True)
        try:
            ok = chk.execute("PRAGMA quick_check").fetchone()
        finally:
            chk.close()
        if not ok or ok[0] != "ok":
            raise RotationError(f"zai_usage_rotate: backup failed quick_check ({ok})")
        os.replace(tmp_fresh, fresh)
        _fsync_dir(fresh.parent)
    except Exception as e:
        _rm(tmp_fresh)
        raise RotationError(f"zai_usage_rotate: could not build next db: {e}") from e

    # 2. Move the OLD generation aside TOGETHER WITH its WAL/SHM. A stale -wal
    #    left behind makes SQLite replay the previous generation's log against
    #    the new file (observed live as "no such table").
    try:
        os.replace(real, closed)
        for suffix in ("-wal", "-shm"):
            side = Path(str(real) + suffix)
            if side.exists():
                os.replace(side, Path(str(closed) + suffix))
        _fsync_dir(closed.parent)
    except OSError as e:
        # Put the old generation back exactly as it was; nothing is live yet.
        for suffix in ("", "-wal", "-shm"):
            src_p, dst_p = Path(str(closed) + suffix), Path(str(real) + suffix)
            if src_p.exists() and not dst_p.exists():
                try:
                    os.replace(src_p, dst_p)
                except OSError:
                    pass
        _rm(fresh)
        raise RotationError(f"zai_usage_rotate: could not close previous db: {e}") from e

    # 3. Point the live name at the new generation. The link is created under a
    #    temp name and VERIFIED to resolve+bind before it can replace the live
    #    name, so there is no instant at which `zai_usage.db` is missing (the
    #    reviewer's CRITICAL).
    tmp_link = db.with_name(f".zai_usage.{stamp}.link")
    try:
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        os.symlink(fresh.name, tmp_link)
        if not tmp_link.resolve().is_file():
            raise RotationError(f"zai_usage_rotate: new link {tmp_link} does not resolve")
        c = sqlite3.connect(f"file:{tmp_link}?mode=ro", uri=True, timeout=5)
        try:
            c.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            c.close()
        os.replace(tmp_link, db)          # <-- atomic generation switch
        _fsync_dir(db.parent)
    except Exception as e:
        # ROLLBACK: restore the previous generation as the live db. We never
        # leave the operator with no usable db (the CRITICAL's core complaint).
        _rm(tmp_link)
        try:
            os.replace(closed, real)
            for suffix in ("-wal", "-shm"):
                side = Path(str(closed) + suffix)
                if side.exists():
                    os.replace(side, Path(str(real) + suffix))
            if db.is_symlink():
                db.unlink()
            os.replace(real, db)          # live name back on the old generation
            _fsync_dir(db.parent)
        except OSError:
            raise RotationError(
                f"zai_usage_rotate: FLIP FAILED ({e}) and rollback also failed — "
                f"the previous generation is intact at {closed}; restore it with: "
                f"mv {closed} {db}") from e
        _rm(fresh)
        raise RotationError(f"zai_usage_rotate: could not switch generations: {e}") from e

    print(f"zai_usage_rotate: closed {closed.name} "
          f"({closed.stat().st_size:,} bytes); live -> {live_path(db).name}")
    return closed


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def archive_dir(db: Path) -> Path:
    return db.parent / ARCHIVE_DIRNAME


def manifest_path(db: Path) -> Path:
    return archive_dir(db) / "MANIFEST.json"


def load_manifest(db: Path) -> dict:
    p = manifest_path(db)
    if not p.is_file():
        return {"rotations": []}
    # A malformed manifest must FAIL LOUDLY, never be silently treated as empty:
    # doing so would forget that an archive was already published and re-commit
    # the same large file — precisely the operator's "avoid re-committing"
    # prohibition (reviewer HIGH: "load_manifest() silently treats invalid JSON
    # as an empty manifest, enabling republish").
    try:
        data = json.loads(p.read_text())
    except ValueError as e:
        raise SystemExit(f"zai_usage_rotate: {p} is corrupt ({e}); refusing to "
                         f"proceed — repair or remove it deliberately") from e
    if not isinstance(data, dict) or not isinstance(data.get("rotations", []), list):
        raise SystemExit(f"zai_usage_rotate: {p} has an unexpected shape; refusing")
    data.setdefault("rotations", [])
    return data


def save_manifest(db: Path, m: dict) -> None:
    """Write the manifest ATOMICALLY (temp + fsync + rename).

    Reviewer HIGH: `write_text()` truncates in place, so an interruption or
    ENOSPC could leave invalid JSON.
    """
    p = manifest_path(db)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.tmp")
    try:
        with open(tmp, "w") as fh:
            json.dump(m, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
        _fsync_dir(p.parent)
    finally:
        _rm(tmp)


def closed_dbs(db: Path) -> "list[Path]":
    """Every closed generation, oldest first. The active file is excluded by
    construction: it is named `zai_usage.active.<stamp>.db`."""
    return sorted(db.parent.glob("zai_usage.closed.*.db"))


def _git(repo: Path, *args: str) -> "tuple[int, str]":
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    return r.returncode, (r.stdout + r.stderr).strip()


def upstream_ref(repo: Path) -> "str | None":
    """The remote-tracking ref for the current branch, or None if there is none."""
    rc, out = _git(repo, "rev-parse", "--abbrev-ref",
                   "--symbolic-full-name", "@{upstream}")
    return out.strip() if rc == 0 and out.strip() else None


def fetch_remote_head(repo: Path | None) -> "str | None":
    """Fetch the upstream branch from the ACTUAL remote; return its real tip.

    Reviewer round-6: `@{upstream}` is a CACHE. It is only updated when we fetch,
    so if the upstream is force-pushed, rebased, or otherwise loses the archive,
    our stale tracking ref still contains it and we would wrongly report the
    archive as published and skip the push. We therefore ASK THE REMOTE
    (`git fetch`, then use the fetched tip) before making any such claim.

    Returns None when there is no upstream or the remote cannot be reached — and
    callers treat None as "not verifiable", never as "published" (fail closed).
    """
    if not repo:
        return None
    ref = upstream_ref(repo)
    if not ref:
        return None
    remote, _, branch = ref.partition("/")
    if not remote or not branch:
        return None
    rc, _ = _git(repo, "fetch", "--quiet", remote, branch)
    if rc != 0:
        return None
    rc, sha = _git(repo, "rev-parse", "FETCH_HEAD")
    return sha.strip().splitlines()[0] if rc == 0 and sha.strip() else None


def pushed_to_remote(repo: Path | None, sha: "str | None") -> bool:
    """Is `sha` reachable from the ACTUAL remote tip? The only authority on
    "did the push land". Never reports a local-only commit as published."""
    if not sha:
        return False
    tip = fetch_remote_head(repo)
    if not tip:
        return False
    rc, _ = _git(repo, "merge-base", "--is-ancestor", sha, tip)
    return rc == 0


def archive_in_remote(repo: Path | None, rel: str) -> bool:
    """Is a commit touching `rel` reachable from the ACTUAL remote tip?

    Fetches first (round 6) so a rewritten upstream cannot be masked by a stale
    tracking ref, and fails closed when the remote cannot be verified.
    """
    tip = fetch_remote_head(repo)
    if not tip:
        return False
    rc, out = _git(repo, "log", "--format=%H", tip, "--", rel)
    return rc == 0 and bool(out.strip())


def local_has(repo: Path, rel: str) -> bool:
    rc, out = _git(repo, "log", "--format=%H", "HEAD", "--", rel)
    return rc == 0 and bool(out.strip())


def _require_inside_repo(repo: Path, *paths: Path) -> "list[str]":
    """Reject a configuration we cannot commit to, BEFORE creating anything.

    Reviewer round-4 MEDIUM: passing an absolute path outside the work tree made
    `git add`/`commit --only` fail only AFTER the archive was created.
    """
    rels = []
    for pth in paths:
        try:
            rels.append(str(pth.resolve().relative_to(repo.resolve())))
        except ValueError:
            raise SystemExit(
                f"zai_usage_rotate: {pth} is outside the repo {repo}; refusing to "
                f"publish — point --db/archive at a path inside the repository")
    return rels


def is_published(db: Path, name: str) -> bool:
    """Has this closed db already been committed? Guards the operator's rule:

    'I would like to avoid re-committing the same large file over and over.'
    """
    m = load_manifest(db)
    return any(r.get("closed") == name for r in m.get("rotations", []))


def pack(closed: Path, outdir: Path) -> Path:
    """gzip a closed db (level 9), DETERMINISTICALLY.

    gzip writes the source mtime into its header, so compressing the same bytes
    twice produced different output — a retry then made a spurious second commit
    and the recorded sha256 could not serve as an identity. mtime=0 pins the
    header, so the archive (and its digest) is a pure function of the input.
    """
    outdir.mkdir(parents=True, exist_ok=True)
    gz = outdir / f"{closed.name}.gz"
    with open(closed, "rb") as src, gzip.GzipFile(
            filename="", mode="wb", compresslevel=9, fileobj=open(gz, "wb"), mtime=0) as dst:
        shutil.copyfileobj(src, dst, length=1024 * 1024)
    return gz


def publish(db: Path, closed: Path, repo: "Path | None",
            dry_run: bool = False,
            lock_timeout: float = ROTATE_LOCK_TIMEOUT) -> dict:
    """PHASE 2 — compress a CLOSED db and commit it exactly once.

    Refuses if the file is already in the manifest (the never-re-commit rule) or
    if the live db still points at it (i.e. it is not actually closed).

    Takes the SAME lock as `rotate()`. The reviewer was explicit: without it two
    publishers can both load the manifest, both append, and each overwrite the
    other — and they can race on the same `.gz.tmp` and archive. The lock must
    cover the whole rotate/publish sequence, not just the rotate half.
    """
    with rotation_lock(db, timeout=lock_timeout):
        return _publish_locked(db, closed, repo, dry_run)


def _publish_locked(db: Path, closed: Path, repo: "Path | None",
                    dry_run: bool = False) -> dict:
    if live_path(db) == closed.resolve():
        raise SystemExit(f"zai_usage_rotate: refusing to publish {closed.name}: "
                         f"it is still the ACTIVE db")
    if is_published(db, closed.name):
        print(f"zai_usage_rotate: {closed.name} already published — nothing to do")
        return {"skipped": True}

    # Pack to a TEMP file and rename only after it is complete+fsync'd, so an
    # ENOSPC mid-gzip cannot leave a truncated archive that looks publishable.
    arch = archive_dir(db)
    arch.mkdir(parents=True, exist_ok=True)
    gz = arch / f"{closed.name}.gz"
    tmp_gz = arch / f".{gz.name}.tmp"
    try:
        # deterministic: mtime=0 so a retry produces byte-identical output
        with open(closed, "rb") as src, gzip.GzipFile(
                filename="", mode="wb", compresslevel=9,
                fileobj=open(tmp_gz, "wb"), mtime=0) as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
        with open(tmp_gz, "rb") as fh:
            os.fsync(fh.fileno())
        # verify the archive really round-trips to a SQLite db before publishing
        # Read the WHOLE stream and verify the inflated SIZE matches the source.
        # Reading only the first bytes would miss truncation, and a truncated
        # gzip raises EOFError on the trailer -- both must be caught (reviewer
        # MEDIUM).
        expect = closed.stat().st_size
        try:
            with gzip.open(tmp_gz, "rb") as fh:
                head = fh.read(16)
                if not head.startswith(b"SQLite format 3"):
                    raise SystemExit(f"zai_usage_rotate: {tmp_gz} is not a gzip of a db")
                total = 16
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
        except (EOFError, OSError) as e:
            raise SystemExit(f"zai_usage_rotate: {tmp_gz} is truncated ({e})") from e
        if total != expect:
            raise SystemExit(f"zai_usage_rotate: {tmp_gz} inflates to {total:,} bytes, "
                             f"expected {expect:,} — refusing to publish")
        os.replace(tmp_gz, gz)
        _fsync_dir(arch)
    except BaseException as e:
        # BaseException so the SystemExit raised by the validation below (as well
        # as any OSError / KeyboardInterrupt) still removes the temp archive
        # (reviewer MEDIUM: `.gz.tmp` was left behind on the validation path).
        _rm(tmp_gz)
        raise SystemExit(f"zai_usage_rotate: could not pack {closed.name}: {e}") from e

    digest = _sha256(gz)
    entry = {
        "closed": closed.name,
        "archive": gz.name,
        "bytes_raw": closed.stat().st_size,
        "bytes_gz": gz.stat().st_size,
        "sha256": digest,
        "published_at": _stamp(),
    }
    if dry_run:
        print(f"[dry-run] would commit {gz} ({entry['bytes_gz']:,} bytes, "
              f"sha256 {digest[:16]}…)")
        return entry

    if not repo:
        m = load_manifest(db)
        if not any(r.get("closed") == closed.name for r in m.get("rotations", [])):
            m["rotations"].append(entry)
            save_manifest(db, m)
        return entry

    # Validate the configuration BEFORE anything is created (reviewer round-4
    # MEDIUM: an absolute path outside the work tree made git fail only after the
    # archive had already been written).
    rel_gz, rel_man = _require_inside_repo(repo, gz, manifest_path(db))

    def _phase(rel: str, message: str, digest_for_log: str) -> str:
        """Commit + push one path, idempotently, and VERIFY the result.

        Returns the commit sha now known to be on the remote. A phase that finds
        nothing to commit is only accepted once the path is confirmed present on
        the UPSTREAM — tolerating "nothing to commit" without that check would
        convert a real staging anomaly into a falsely-successful phase (reviewer
        round-5 MEDIUM).
        """
        remote_ok = archive_in_remote(repo, rel)
        if not remote_ok:
            if not local_has(repo, rel) or _git(repo, "status", "--porcelain", "--", rel)[1].strip():
                rc, out = _git(repo, "add", rel)
                if rc != 0:
                    raise SystemExit(f"zai_usage_rotate: git add {rel} failed: {out[:200]}")
                rc, out = _git(repo, "commit", "-m", message, "--only", rel)
                if rc != 0 and "nothing to commit" not in out:
                    raise SystemExit(f"zai_usage_rotate: git commit failed for {rel}: "
                                     f"{out[:250]}")
            rc, out = _git(repo, "push")
            if rc != 0:
                raise SystemExit(f"zai_usage_rotate: git push failed: {out[:250]}; "
                                 f"{rel} is committed locally and will be retried")
            remote_ok = archive_in_remote(repo, rel)
            if not remote_ok:
                raise SystemExit(f"zai_usage_rotate: push reported success but {rel} is "
                                 f"NOT reachable from {upstream_ref(repo)} — refusing to "
                                 f"treat this phase as complete")
        rc, sha = _git(repo, "log", "--format=%H", "-1", "HEAD", "--", rel)
        return sha.strip().splitlines()[0] if sha.strip() else ""

    # Phase 1 — the archive.
    _phase(rel_gz,
           f"data(usage): archive closed zai_usage db {closed.name}\n\n"
           f"{entry['bytes_raw']:,} bytes raw -> {entry['bytes_gz']:,} bytes gz\n"
           f"sha256: {digest}",
           digest)

    # Phase 2 — the manifest, only once the ARCHIVE is confirmed on the remote.
    m = load_manifest(db)
    if not any(r.get("closed") == closed.name for r in m.get("rotations", [])):
        m["rotations"].append(entry)
        save_manifest(db, m)
    _phase(rel_man, f"data(usage): record archive {closed.name} in the manifest", digest)

    print(f"zai_usage_rotate: published {gz.name} to {repo}")
    return entry


def main(argv: "list[str] | None" = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("--db", default=str(DEFAULT_DB),
                    help=f"live usage db (default {DEFAULT_DB})")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                    help=f"rotate above this many bytes (default {DEFAULT_LIMIT:,})")
    ap.add_argument("--repo", default=None,
                    help="repo to commit into (required for publish to push)")
    ap.add_argument("--lock-timeout", type=float, default=ROTATE_LOCK_TIMEOUT,
                    help=f"seconds to wait for the rotation lock (default {ROTATE_LOCK_TIMEOUT:.0f})")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("cmd", choices=["status", "rotate", "publish"],
                    help="status: report; rotate: close+start (phase 1); "
                         "publish: commit a closed db once (phase 2)")
    a = ap.parse_args(argv)

    db = Path(a.db).expanduser()
    if a.cmd == "status":
        real = live_path(db)
        size = _db_bytes(db)
        print(f"live:  {db}")
        print(f"file:  {real.name}")
        print(f"bytes: {size:,}  (limit {a.limit:,})")
        print(f"due:   {'YES' if size >= a.limit else 'no'}")
        m = load_manifest(db)
        print(f"published rotations: {len(m.get('rotations', []))}")
        for r in m.get("rotations", []):
            print(f"  {r.get('closed')} -> {r.get('archive')} ({r.get('bytes_gz'):,} gz)")
        return 0

    if a.cmd == "rotate":
        closed = rotate(db, a.limit, dry_run=a.dry_run, lock_timeout=a.lock_timeout)
        if closed is None:
            print(f"zai_usage_rotate: {_db_bytes(db):,} bytes, below "
                  f"{a.limit:,} — nothing to do")
        return 0

    # publish: operate on every closed db not yet in the manifest
    arch = archive_dir(db)
    # only CLOSED generations are publishable — never the active file
    candidates = sorted(db.parent.glob("zai_usage.closed.*.db"))
    if not candidates:
        print("zai_usage_rotate: no closed db found to publish")
        return 0
    for closed in candidates:
        publish(db, closed, Path(a.repo).expanduser() if a.repo else None,
                dry_run=a.dry_run, lock_timeout=a.lock_timeout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
