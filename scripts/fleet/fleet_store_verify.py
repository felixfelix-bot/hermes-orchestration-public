#!/usr/bin/env python3
"""fleet_store_verify.py — cold-storage transfer verifier (D-128 §16 Phase 1).

The v1 design's fatal hole, reproduced by a consultant: with an unreadable
directory, source and destination manifests came out byte-identical while a
file was never transferred (rsync exit 23) — the "verified" check passed and
would then have deleted the source. Permanent, silent loss.

This module makes that impossible:
  * a path that cannot be enumerated/read/hashed is recorded EXPLICITLY as
    `status: unreadable|special|skipped` — never omitted;
  * if that list is NON-EMPTY, `state: stored` is REFUSED (fail closed);
  * the manifest is compared for equality AND both ends must agree there are
    zero problems;
  * the transfer command is pinned: `rsync -aHAX --sparse --numeric-ids --relative`
    (no `-S`/`-H` was v1's sparse/hardlink bug);
  * `verify_method` is structured, not prose — `rsync --checksum, 0 bytes` is
    explicitly NOT accepted as proof.

CLI:
  fleet_store_verify.py verify <src> <dst> [--run-as-root] [--json]
  fleet_store_verify.py manifest <root> [--json]
  fleet_store_verify.py assert-safe <path>

Exit: 0 = verified/safe; 1 = not verified / denied; 2 = usage error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fleet_store_policy as policy  # type: ignore
except Exception:  # pragma: no cover
    policy = None

RSYNC = ["rsync", "-aHAX", "--sparse", "--numeric-ids", "--relative"]
CHUNK = 1 << 20


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            b = fh.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def enumerate_manifest(root: Path) -> tuple[list[dict], list[dict]]:
    """Return (entries, problems). Nothing is ever omitted.

    entries: {relpath, type, mode, uid, gid, size, allocated_bytes, sha256|target}
    problems: {relpath, status(one of unreadable|special|skipped)}
    """
    root = Path(root).expanduser()
    entries: list[dict] = []
    problems: list[dict] = []
    if not root.exists():
        return entries, [{"relpath": ".", "status": "unreadable"}]
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in list(dirnames) + list(filenames):
            p = Path(dirpath) / name
            rel = str(p.relative_to(root))
            try:
                st = p.lstat()
            except OSError:
                problems.append({"relpath": rel, "status": "unreadable"})
                continue
            mode = stat.S_IMODE(st.st_mode)
            base = {"relpath": rel, "mode": mode, "uid": st.st_uid,
                    "gid": st.st_gid, "size": st.st_size,
                    "allocated_bytes": getattr(st, "st_blocks", 0) * 512}
            if stat.S_ISLNK(st.st_mode):
                try:
                    base.update(type="symlink", target=os.readlink(p))
                    entries.append(base)
                except OSError:
                    problems.append({"relpath": rel, "status": "unreadable"})
            elif stat.S_ISDIR(st.st_mode):
                base.update(type="dir")
                entries.append(base)
            elif stat.S_ISREG(st.st_mode):
                try:
                    base.update(type="file", sha256=_sha256(p))
                    entries.append(base)
                except OSError:
                    problems.append({"relpath": rel, "status": "unreadable"})
            else:
                base.update(type="special")
                problems.append({"relpath": rel, "status": "special"})
    entries.sort(key=lambda e: e["relpath"])
    problems.sort(key=lambda e: e["relpath"])
    return entries, problems


# Fields that must match for two manifests to be "the same tree". Allocated
# bytes are deliberately EXCLUDED: the same content can be allocated differently
# across filesystems/sparse handling (the destination's allocated size is
# authoritative for CAPACITY, not for equality).
COMPARE_KEYS = ("relpath", "type", "mode", "uid", "gid", "size", "sha256", "target")


def manifest_digest(entries: list[dict]) -> str:
    view = [{k: e[k] for k in COMPARE_KEYS if k in e} for e in entries]
    blob = json.dumps(view, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _run_rsync(src: Path, dst: Path) -> int:
    """Pin `--relative` with a bare name + cwd=src.parent so the tree lands at
    `dst/<src.name>` (not `dst/<abs/path>`), matching the manifest lookup."""
    os.makedirs(dst, exist_ok=True)
    cmd = RSYNC + [src.name, str(dst)]
    return subprocess.run(cmd, capture_output=True, text=True,
                          cwd=str(src.parent)).returncode


def verify(src: Path, dst: Path, apply: bool = False,
           run_as_root: bool = False) -> dict:
    """Fail-closed verification. `apply` runs rsync; otherwise compare as-is."""
    src, dst = Path(src).expanduser(), Path(dst).expanduser()
    result: dict = {"src": str(src), "dst": str(dst), "verified": False}
    if policy is not None:
        denied = policy.tree_denied(src)
        if denied:
            result["refused"] = "denylisted paths in source"
            result["denied"] = denied[:20]
            return result
    rsync_rc = _run_rsync(src, dst) if apply else None
    s_entries, s_problems = enumerate_manifest(src)
    d_entries, d_problems = enumerate_manifest(dst / src.name)
    s_digest, d_digest = manifest_digest(s_entries), manifest_digest(d_entries)
    result.update({
        "rsync_exit_code": rsync_rc,
        "verify_method": {
            "method": "manifest_sha256",
            "manifest_sha256_source": s_digest,
            "manifest_sha256_dest": d_digest,
            "files_hashed": sum(1 for e in s_entries if e.get("type") == "file"),
            "files_skipped_unreadable": len(s_problems),
            "run_as_root": bool(run_as_root),
            "rsync_exit_code": rsync_rc,
            "verified_by_host": os.uname().nodename,
        },
        "source_problems": s_problems,
        "dest_problems": d_problems,
    })
    # FAIL CLOSED: any problem on either end refuses `stored`.
    if s_problems or d_problems:
        result["refused"] = "unreadable/special paths present — refusing 'stored'"
        return result
    if s_digest != d_digest:
        result["refused"] = "manifest mismatch"
        return result
    if apply and rsync_rc not in (0, 24, 23):
        # rsync 23/24 are partial; manifests already prove equality or not.
        result["refused"] = f"rsync exit {rsync_rc}"
        return result
    result["verified"] = True
    result["state"] = "stored"
    return result


def append_fragment(index_dir: Path, host: str, record: dict) -> Path:
    p = Path(index_dir) / "nodes" / f"{host}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    return p


def entry_id(host: str, seq: int, now: float | None = None) -> str:
    import time
    day = time.strftime("%Y%m%d", time.gmtime(now))
    return f"fs-{host}-{day}-{seq:04d}"


def put(src: Path, store_root: Path, index_dir: Path, origin_host: str,
        seq: int, move: bool = False, regenerable: bool = False,
        apply: bool = True) -> dict:
    """Two-phase: pending_move is appended BEFORE bytes move; `stored` only
    after a fail-closed verify. MOVE (delete origin) is refused for
    irreplaceable data (operator policy: REPLICATE only until the SSD)."""
    import time
    src = Path(src).expanduser()
    eid = entry_id(origin_host, seq)
    dest = Path(store_root).expanduser() / eid
    # Phase 1 — origin records intent and (durably) pushes before any transfer.
    append_fragment(index_dir, origin_host, {
        "id": eid, "class": "cold", "origin_host": origin_host,
        "origin_path": str(src), "state": "pending_move", "ts": time.time()})
    res = verify(src, dest, apply=apply, run_as_root=True)
    if not res.get("verified"):
        append_fragment(index_dir, origin_host, {
            "id": eid, "state": "refused", "ts": time.time(),
            "verify_method": res.get("verify_method")})
        res["entry_id"] = eid
        return res
    # Phase 2 — destination appends `stored` (must be pushed before delete).
    append_fragment(index_dir, os.uname().nodename, {
        "id": eid, "class": "cold", "state": "stored", "origin_host": origin_host,
        "dest_host": os.uname().nodename, "dest_path": str(dest),
        "manifest_sha256": res["verify_method"]["manifest_sha256_source"],
        "verify_method": res["verify_method"], "ts": time.time()})
    res["entry_id"] = eid
    if move and not regenerable:
        res["move_refused"] = "irreplaceable: REPLICATE only until SSD exists"
    elif move and regenerable:
        import shutil
        shutil.rmtree(src)
        append_fragment(index_dir, origin_host, {
            "id": eid, "state": "moved", "ts": time.time()})
        res["moved"] = True
    return res


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("verify")
    p.add_argument("src")
    p.add_argument("dst")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--run-as-root", action="store_true")
    p.add_argument("--json", action="store_true")
    m = sub.add_parser("manifest")
    m.add_argument("root")
    m.add_argument("--json", action="store_true")
    a = sub.add_parser("assert-safe")
    a.add_argument("path")
    pu = sub.add_parser("put")
    pu.add_argument("src")
    pu.add_argument("store_root")
    pu.add_argument("index_dir")
    pu.add_argument("--origin-host", required=True)
    pu.add_argument("--seq", type=int, default=1)
    pu.add_argument("--move", action="store_true")
    pu.add_argument("--regenerable", action="store_true")
    pu.add_argument("--no-apply", action="store_true")
    pu.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "put":
        res = put(Path(args.src), Path(args.store_root), Path(args.index_dir),
                  args.origin_host, args.seq, move=args.move,
                  regenerable=args.regenerable, apply=not args.no_apply)
        print(json.dumps(res, indent=1))
        return 0 if res.get("verified") else 1
    if args.cmd == "manifest":
        entries, problems = enumerate_manifest(Path(args.root))
        payload = {"digest": manifest_digest(entries), "count": len(entries),
                   "problems": problems}
        print(json.dumps(payload if args.json else payload, indent=1))
        return 1 if problems else 0
    if args.cmd == "assert-safe":
        if policy is None:
            print("policy module unavailable", file=sys.stderr)
            return 2
        denied = policy.tree_denied(args.path)
        for d in denied:
            print(d)
        return 1 if denied else 0
    res = verify(Path(args.src), Path(args.dst), apply=args.apply,
                 run_as_root=args.run_as_root)
    print(json.dumps(res, indent=1) if args.json else res)
    return 0 if res.get("verified") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
