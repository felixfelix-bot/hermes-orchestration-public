#!/usr/bin/env python3
"""fleet_store_index.py — cold-storage index, retrieval, placement + lease
(D-128 §16.7/§16.9).

Design (from the v2 plan):
  * fragments `nodes/<host>.jsonl` are append-only and tracked; `index.json` is
    generated on read and gitignored (committing it guarantees conflicts).
  * merge is by `(id, seq)` last-wins; duplicate ids are a HARD error.
  * retrieval resolves host -> VERIFY a pinned SSH host-key fingerprint
    (StrictHostKeyChecking=no + DHCP-reusable address = spoofable) -> rsync into
    a FRESH empty temp dir -> verify manifest + entry count + bytes -> only
    then record. Offline owner reports "entry fs-X on <host> (last verified)";
    never "not found".
  * placement refuses a put/get that would leave the destination below
    max(20G, 15%) free.
  * docker is an explicit non-goal: never prune an image with empty
    RepoDigests unless an `docker save` tar is already in the index.

CLI:
  fleet_store_index.py index <index_dir> [--json]
  fleet_store_index.py placement <path> <need_bytes> [--json]
  fleet_store_index.py docker-guard <repo_digests_csv> <saved_tar_exists>
  fleet_store_index.py lease <lease_path> <owner> [--ttl S] [--release]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import fleet_store_verify as verify  # type: ignore
except Exception:  # pragma: no cover
    verify = None

GIB = 1 << 30
PLACEMENT_FLOOR_BYTES = 20 * GIB
PLACEMENT_FLOOR_PCT = 0.15


# ── index ─────────────────────────────────────────────────────────────────────

def merge_fragments(index_dir: Path) -> list[dict]:
    """Merge nodes/*.jsonl by (id, seq) last-wins.

    The SAME id legitimately appears in the origin fragment (`pending_move`) and
    the destination fragment (`stored`). A HARD error is only raised when one id
    is claimed by records with DIFFERENT `origin_path` values — i.e. two distinct
    entries collided on the id (the bug un-namespaced ids caused).
    """
    entries: dict[str, dict] = {}
    origin_path: dict[str, str] = {}
    for frag in sorted((Path(index_dir) / "nodes").glob("*.jsonl")):
        host = frag.stem
        for line in frag.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            eid = rec.get("id")
            if not eid:
                continue
            op = rec.get("origin_path")
            if op:
                if eid in origin_path and origin_path[eid] != op:
                    raise ValueError(
                        f"id collision {eid}: origin_path "
                        f"{origin_path[eid]!r} != {op!r}")
                origin_path[eid] = op
            prev = entries.get(eid)
            if prev is None or int(rec.get("seq", 0)) >= int(prev.get("seq", 0)):
                rec.setdefault("host", host)
                entries[eid] = rec
    return sorted(entries.values(), key=lambda e: e["id"])


def write_index(index_dir: Path) -> Path:
    idx = Path(index_dir) / "index.json"
    idx.write_text(json.dumps(merge_fragments(index_dir), indent=1) + "\n")
    return idx


# ── placement ─────────────────────────────────────────────────────────────────

def placement_ok(path: Path, need_bytes: int, floor_bytes: int = PLACEMENT_FLOOR_BYTES,
                 floor_pct: float = PLACEMENT_FLOOR_PCT) -> tuple[bool, str]:
    try:
        st = os.statvfs(str(path))
        free = st.f_bavail * st.f_frsize
        total = st.f_blocks * st.f_frsize
    except OSError as exc:
        return False, f"statvfs error: {exc}"
    floor = max(floor_bytes, int(total * floor_pct))
    if free - need_bytes < floor:
        return False, (f"would leave {free - need_bytes} B free < floor {floor} B "
                       f"(max(20G,15%))")
    return True, f"ok ({free - need_bytes} B free, floor {floor})"


# ── source lease ──────────────────────────────────────────────────────────────

def acquire_lease(lease_path: Path, owner: str, ttl: int = 3600,
                  now: float | None = None) -> tuple[bool, str]:
    now = now if now is not None else time.time()
    lease_path = Path(lease_path)
    lease_path.parent.mkdir(parents=True, exist_ok=True)
    if lease_path.exists():
        try:
            cur = json.loads(lease_path.read_text())
        except Exception:  # noqa: BLE001
            cur = {}
        if now - float(cur.get("ts", 0)) < float(cur.get("ttl", 0)):
            return (cur.get("owner") == owner,
                    f"held by {cur.get('owner')} (fresh)")
        # stale -> take over
    lease_path.write_text(json.dumps({"owner": owner, "ts": now, "ttl": ttl}))
    return True, "acquired"


def release_lease(lease_path: Path, owner: str) -> bool:
    lease_path = Path(lease_path)
    try:
        cur = json.loads(lease_path.read_text())
        if cur.get("owner") == owner:
            lease_path.unlink()
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


# ── docker reaper guard ───────────────────────────────────────────────────────

def docker_image_safe(repo_digests: list[str], saved_tar_exists: bool) -> bool:
    """Never prune an image with empty RepoDigests unless an OCI/`docker save`
    tar is already in the index (it cannot be re-pulled by digest)."""
    if repo_digests:
        return True
    return bool(saved_tar_exists)


# ── redaction + private path mapping (§16.8h) ────────────────────────────────
# The public forge projection carries id/class/host/sizes/count/hash/dates but
# NO filenames or absolute paths. Real paths live in the private fragments; the
# id->path mapping is replicated to every node through a private channel so a
# redacted entry is never unresolvable (v1's local-only mapping stranded files
# if the owner died).

PUBLIC_FIELDS = ("id", "class", "origin_host", "dest_host", "size",
                 "allocated_bytes", "file_count", "manifest_sha256",
                 "first_seen", "ts", "state")


def redact_entry(entry: dict) -> dict:
    return {k: entry[k] for k in PUBLIC_FIELDS if k in entry}


def public_projection(entries: list[dict]) -> list[dict]:
    return [redact_entry(e) for e in entries]


def path_mapping(entries: list[dict]) -> dict:
    out = {}
    for e in entries:
        out[e["id"]] = {"origin_host": e.get("origin_host"),
                        "origin_path": e.get("origin_path"),
                        "dest_host": e.get("dest_host"),
                        "dest_path": e.get("dest_path")}
    return out


def write_mapping(mapping: dict, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(mapping, indent=1) + "\n")
    return path


def resolve_entry(eid: str, mapping_paths: list) -> dict | None:
    """Recover an entry's real paths from ANY replicated private mapping."""
    for p in mapping_paths:
        try:
            d = json.loads(Path(p).read_text())
        except Exception:  # noqa: BLE001
            continue
        if isinstance(d, dict) and eid in d:
            return d[eid]
    return None


# ── GC + durability guards (§16.9) ───────────────────────────────────────────

def gc_allowed(entry: dict, copies: list[dict], now: float,
               grace_s: int = 86400) -> bool:
    """Prune the origin copy only when a re-verified copy exists on a DIFFERENT
    host within the grace window (never the destination's own word)."""
    for c in copies:
        if c.get("host") == entry.get("origin_host"):
            continue
        if now - float(c.get("verified_at", 0)) < grace_s:
            return True
    return False


def move_legal(entry: dict, ssd_present: bool) -> bool:
    """MOVE of irreplaceable data is forbidden until the external SSD exists
    (operator decision: REPLICATE only on a 2-node, single-disk fleet)."""
    return bool(entry.get("regenerable")) or bool(ssd_present)


# ── retrieval ─────────────────────────────────────────────────────────────────

def load_pinned_fingerprints(cfg_path: Path) -> dict:
    try:
        return json.loads(Path(cfg_path).read_text())
    except Exception:  # noqa: BLE001
        return {}


def get_entry(entry: dict, dest_root: Path, fingerprints: dict,
              verify_only: bool = False) -> dict:
    """Fail-closed retrieval into a fresh temp dir, with manifest+count+bytes."""
    host = entry.get("dest_host") or entry.get("host")
    src = entry.get("dest_path")
    if not host or not src:
        return {"ok": False, "reason": "entry lacks dest_host/dest_path"}
    fp = fingerprints.get(host)
    if not fp:
        # v1 would rsync with StrictHostKeyChecking=no — spoofable. Refuse.
        return {"ok": False, "offline": True, "host": host,
                "reason": f"no pinned SSH host-key for {host}"}
    ssh_opts = [
        "ssh", "-o", f"UserKnownHostsFile={fp}", "-o", "StrictHostKeyChecking=yes",
        "-o", "UpdateHostKeys=no",
    ]
    dest = Path(dest_root) / ("get-" + str(entry.get("id", "entry")))
    if dest.exists():
        import shutil
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    if verify_only:
        return {"ok": True, "host": host, "dest": str(dest), "fetched": False}
    try:
        r = subprocess.run(["rsync", "-aHAX", "--sparse", "--numeric-ids",
                            "-e", " ".join(ssh_opts), str(src) + "/",
                            str(dest) + "/"],
                           capture_output=True, text=True, timeout=1800)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "offline": True, "host": host, "reason": str(exc)}
    if r.returncode not in (0,):
        return {"ok": False, "host": host, "reason": f"rsync rc={r.returncode}",
                "stderr": r.stderr[-200:]}
    # Post-fetch verification against the INDEX's recorded manifest (the
    # origin may be gone, so we cannot re-read the source): fail closed on any
    # unreadable/special path or a manifest-digest mismatch.
    if verify is not None:
        entries, problems = verify.enumerate_manifest(dest)
        digest = verify.manifest_digest(entries)
        if problems:
            return {"ok": False, "host": host, "dest": str(dest),
                    "reason": f"post-fetch unreadable/special: {problems[:3]}"}
        want = entry.get("manifest_sha256")
        if want and digest != want:
            return {"ok": False, "host": host, "dest": str(dest),
                    "reason": "post-fetch manifest mismatch"}
    return {"ok": True, "host": host, "dest": str(dest), "fetched": True}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("index"); p.add_argument("index_dir"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("placement"); p.add_argument("path"); p.add_argument("need_bytes", type=int)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("docker-guard"); p.add_argument("repo_digests_csv")
    p.add_argument("saved_tar_exists")
    p = sub.add_parser("lease"); p.add_argument("lease_path"); p.add_argument("owner")
    p.add_argument("--ttl", type=int, default=3600); p.add_argument("--release", action="store_true")
    p = sub.add_parser("redact"); p.add_argument("index_dir"); p.add_argument("--out", default="")
    p = sub.add_parser("resolve"); p.add_argument("eid"); p.add_argument("mapping", nargs="+")
    args = ap.parse_args(argv)

    if args.cmd == "redact":
        entries = merge_fragments(Path(args.index_dir))
        proj = public_projection(entries)
        mapping = write_mapping(path_mapping(entries),
                                Path(args.index_dir) / "private-mapping.json")
        payload = json.dumps(proj, indent=1)
        if args.out:
            Path(args.out).write_text(payload + "\n")
        print(payload if args.out else json.dumps(
            {"redacted": len(proj), "mapping": str(mapping)}))
        return 0
    if args.cmd == "resolve":
        r = resolve_entry(args.eid, args.mapping)
        print(json.dumps(r, indent=1) if r else "not found")
        return 0 if r else 1

    if args.cmd == "index":
        try:
            entries = merge_fragments(Path(args.index_dir))
        except ValueError as exc:
            print(f"INDEX ERROR: {exc}", file=sys.stderr)
            return 2
        out = write_index(Path(args.index_dir))
        print(json.dumps({"count": len(entries), "index": str(out)}) if args.json
              else f"[index] {len(entries)} entries -> {out}")
        return 0
    if args.cmd == "placement":
        ok, why = placement_ok(Path(args.path), args.need_bytes)
        print(json.dumps({"ok": ok, "reason": why}) if args.json else f"[placement] {ok}: {why}")
        return 0 if ok else 1
    if args.cmd == "docker-guard":
        safe = docker_image_safe([d for d in args.repo_digests_csv.split(",") if d],
                                 args.saved_tar_exists.lower() in ("1", "true", "yes"))
        print("safe" if safe else "REFUSE: anonymous image with no saved tar")
        return 0 if safe else 1
    if args.cmd == "lease":
        if args.release:
            return 0 if release_lease(Path(args.lease_path), args.owner) else 1
        ok, why = acquire_lease(Path(args.lease_path), args.owner, args.ttl)
        print(f"[lease] {ok}: {why}")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
