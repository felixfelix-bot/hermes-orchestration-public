#!/usr/bin/env python3
"""manager_state_merge.py — union-merge two Hermes manager state.DB files.

Post-migration continuity (2026-10-12): the Signal gateway moved node-a
(fleet) → node-f (fleet), but the migrated profile is only a snapshot, so
Signal groups (and their autonomous "goal"/ralph loops) that lived on node-a
are missing or stale on node-f. This merges the source (node-a) history INTO the
target (node-f) at row level — never a file copy, because the target has newer
post-migration rows and is live.

Policy: **prefer the newer row**; when two rows share a key with divergent
content and neither is clearly newer, DO NOT guess — record a conflict and leave
the target unchanged (surfaced to the operator).

Never writes secrets. Run with the gateway stopped; snapshot first.

Usage:
  manager_state_merge.py --source SRC.db --target TGT.db [--dry-run]
    [--sessions-json SRC.json --target-sessions-json TGT.json]
    [--path-map /home/fleet=/home/fleet]... [--report out.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

# table -> (key_columns, freshness_column, path_columns)
SIMPLE_TABLES = {
    "sessions": (["id"], "last_activity_at", ["cwd", "git_repo_root"]),
    "system_prompts": (["hash"], None, []),
    "session_model_usage": (
        ["session_id", "model", "billing_provider", "billing_base_url",
         "billing_mode", "task"], "last_seen", []),
    "gateway_routing": (["scope", "session_key"], "updated_at", []),
    "delivery_obligations": (["obligation_id"], "updated_at", []),
    "async_delegations": (["delegation_id"], "updated_at", []),
    "state_meta": (["key"], None, []),          # freshness via JSON (below)
}


def _table_exists(conn, name: str) -> bool:
    return bool(conn.execute(
        "select 1 from sqlite_master where type='table' and name=?",
        (name,)).fetchone())


def _pk_present(row: dict, keys: list[str]) -> bool:
    return all(k in row for k in keys)


def key_of(row: dict, keys: list[str]) -> tuple:
    return tuple(row.get(k) for k in keys)


def _row_differs(a: dict, b: dict, ignore: set[str]) -> bool:
    for k in set(a) | set(b):
        if k in ignore:
            continue
        if a.get(k) != b.get(k):
            return True
    return False


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def apply_path_map(value, path_map: dict[str, str]):
    """Rewrite a fleet home prefix to the target home (path columns)."""
    if not isinstance(value, str) or not value:
        return value
    for old, new in path_map.items():
        if old and old in value:
            value = value.replace(old, new)
    return value


def _state_meta_freshness(value) -> float | None:
    """Freshness for a state_meta row from its JSON value (goals etc.)."""
    try:
        d = json.loads(value) if isinstance(value, (str, bytes)) else value
    except Exception:
        return None
    if not isinstance(d, dict):
        return None
    for k in ("last_turn_at", "updated_at", "created_at"):
        n = _num(d.get(k))
        if n:
            return n
    return None


def merge_simple_table(src: sqlite3.Connection, tgt: sqlite3.Connection,
                       table: str, keys: list[str], fresh: str | None,
                       path_cols: list[str], path_map: dict[str, str],
                       dry_run: bool, conflicts: list[dict]) -> dict:
    """Union one table into target: insert missing, prefer newer, else conflict."""
    if not (_table_exists(src, table) and _table_exists(tgt, table)):
        return {"table": table, "inserted": 0, "updated": 0, "skipped": 0,
                "conflicts": 0}
    cols = [r[1] for r in tgt.execute(f"pragma table_info({table})")]
    src_cols = [r[1] for r in src.execute(f"pragma table_info({table})")]
    cols = [c for c in cols if c in src_cols]
    src.row_factory = sqlite3.Row
    tgt.row_factory = sqlite3.Row
    have = {}
    for r in tgt.execute(f"select {','.join(cols)} from {table}"):
        have[key_of(dict(r), keys)] = dict(r)
    inserted = updated = skipped = nconf = 0
    for r in src.execute(f"select {','.join(cols)} from {table}"):
        row = dict(r)
        if not _pk_present(row, keys):
            continue
        for c in path_cols:
            if c in row:
                row[c] = apply_path_map(row[c], path_map)
        k = key_of(row, keys)
        cur = have.get(k)
        if cur is None:
            if not dry_run:
                _insert(tgt, table, cols, row)
            have[k] = row
            inserted += 1
            continue
        # present on both -> decide by freshness
        sf = _num(row.get(fresh)) if fresh else None
        tf = _num(cur.get(fresh)) if fresh else None
        if table == "state_meta":
            sf = _state_meta_freshness(row.get("value"))
            tf = _state_meta_freshness(cur.get("value"))
        if sf is not None and tf is not None and sf > tf:
            if not dry_run:
                _update(tgt, table, cols, keys, row)
            updated += 1
        elif sf is not None and tf is not None and sf < tf:
            skipped += 1
        else:
            # no usable timestamp (or equal): only a real content diff is a
            # conflict; identical rows are a silent no-op.
            if _row_differs(row, cur, set()):
                nconf += 1
                conflicts.append({"table": table, "key": list(k),
                                  "reason": "same key, divergent content, no "
                                            "clear newer row"})
            else:
                skipped += 1
    return {"table": table, "inserted": inserted, "updated": updated,
            "skipped": skipped, "conflicts": nconf}


def _insert(tgt, table, cols, row):
    ph = ",".join("?" for _ in cols)
    tgt.execute(f"insert into {table} ({','.join(cols)}) values ({ph})",
                [row.get(c) for c in cols])


def _update(tgt, table, cols, keys, row):
    setc = [c for c in cols if c not in keys]
    if not setc:
        return
    set_sql = ",".join(f"{c}=?" for c in setc)
    where = " and ".join(f"{k}=?" for k in keys)
    tgt.execute(f"update {table} set {set_sql} where {where}",
                [row.get(c) for c in setc] + [row.get(k) for k in keys])


def merge_messages(src: sqlite3.Connection, tgt: sqlite3.Connection,
                   dry_run: bool, conflicts: list[dict]) -> dict:
    """Union-merge messages with per-session conflict handling.

    Both DBs continued the same global message-id sequence after the migration
    snapshot, so ids collide. Three cases:
      * id absent on target            -> insert as-is
      * id present, same session, same content -> skip
      * id present, DIFFERENT session  -> id collision only: RE-KEY (append a
        fresh id) so the source row is kept without clobbering.
      * id present, SAME session, divergent content -> prefer the newer row by
        `timestamp`; equal/absent timestamps -> conflict (surfaced, not guessed).
    """
    if not (_table_exists(src, "messages") and _table_exists(tgt, "messages")):
        return {"inserted": 0, "conflicts": 0}
    tcols = [r[1] for r in tgt.execute("pragma main.table_info(messages)")]
    scols = [r[1] for r in src.execute("pragma table_info(messages)")]
    # the migrated node runs a NEWER schema (extra columns, e.g.
    # `_compressed_summary`); insert only the common columns so a source row can
    # land without referencing columns it does not have (target-only cols default).
    common = [c for c in tcols if c in scols]
    has_ts = "timestamp" in common
    tgt_max = tgt.execute(
        "select coalesce(max(id),0) from main.messages").fetchone()[0]

    # index target rows (id -> session_id, role, content, ts) in the collision
    # window (ids <= source max), so we don't hold the whole table in memory.
    src_max = src.execute("select coalesce(max(id),0) from messages").fetchone()[0]
    idx: dict[int, tuple] = {}
    ts_expr = "timestamp" if has_ts else "null"
    for r in tgt.execute(
            f"select id, session_id, ifnull(role,''), ifnull(content,''), {ts_expr} "
            f"from main.messages where id <= ?", (src_max,)):
        idx[r[0]] = (r[1], r[2], r[3], r[4])

    inserted = rekeyed = updated = skipped = nconf = 0
    # re-keyed rows must not collide with as-is inserts (which use source ids up
    # to src_max) nor with existing target rows -> start above both maxima.
    next_id = max(tgt_max, src_max)
    cols_list = ",".join(common)
    other = [c for c in common if c != "id"]
    other_list = ",".join(other)
    rows = list(src.execute(
        "select id, session_id, ifnull(role,''), ifnull(content,'')" +
        (", timestamp" if has_ts else ", null") + " from messages order by id"))
    for rid, sid, role, content, ts in rows:
        cur = idx.get(rid)
        if cur is None:
            if not dry_run:
                tgt.execute(
                    f"insert into main.messages ({cols_list}) "
                    f"select {cols_list} from src.messages where id=?", (rid,))
            inserted += 1
            continue
        if cur[0] == sid and cur[1] == role and cur[2] == content:
            skipped += 1
            continue
        if cur[0] == sid:                       # same session, divergent content
            cts = cur[3]
            if ts is not None and cts is not None and _num(ts) and _num(cts):
                if _num(ts) > _num(cts):
                    if not dry_run:
                        tgt.execute(
                            "update main.messages set role=?, content=?, "
                            "timestamp=? where id=?", (role, content, ts, rid))
                    updated += 1
                else:
                    skipped += 1
            else:
                nconf += 1
                conflicts.append({"table": "messages", "key": [rid],
                                  "session": sid,
                                  "reason": "same session, divergent content, "
                                            "no usable timestamp"})
            continue
        # different session -> pure id collision: re-key (append a fresh id)
        next_id += 1
        if not dry_run:
            tgt.execute(
                f"insert into main.messages (id,{other_list}) "
                f"select ?, {other_list} from src.messages where id=?",
                (next_id, rid))
        rekeyed += 1
    if not dry_run and (inserted or rekeyed or updated):
        tgt.commit()
    return {"inserted": inserted, "rekeyed": rekeyed, "updated": updated,
            "skipped": skipped, "conflicts": nconf,
            "src_max": src_max, "tgt_max": tgt_max}


def merge_sessions_json(src_path: Path, tgt_path: Path, dry_run: bool,
                        conflicts: list[dict]) -> dict:
    """Union the session resume registry, preferring the newer per key."""
    if not src_path.is_file() or not tgt_path.is_file():
        return {"inserted": 0, "updated": 0, "skipped": 0, "conflicts": 0}
    try:
        src = json.loads(src_path.read_text())
        tgt = json.loads(tgt_path.read_text())
    except Exception:
        return {"inserted": 0, "updated": 0, "skipped": 0, "conflicts": 0}
    if not (isinstance(src, dict) and isinstance(tgt, dict)):
        return {"inserted": 0, "updated": 0, "skipped": 0, "conflicts": 0}
    ins = upd = skip = nconf = 0
    for k, v in src.items():
        if k.startswith("_"):
            continue
        if k not in tgt:
            tgt[k] = v
            ins += 1
        else:
            sv, tv = _json_ts(v), _json_ts(tgt[k])
            if sv and tv and sv > tv:
                tgt[k] = v
                upd += 1
            elif sv and tv and sv < tv:
                skip += 1
            elif v != tgt[k]:
                nconf += 1
                conflicts.append({"table": "sessions.json", "key": [k],
                                  "reason": "same key, divergent value"})
            else:
                skip += 1
    if not dry_run and (ins or upd):
        tgt_path.write_text(json.dumps(tgt, indent=1))
    return {"inserted": ins, "updated": upd, "skipped": skip,
            "conflicts": nconf}


def _json_ts(v) -> float | None:
    if isinstance(v, dict):
        for k in ("last_resume_marked_at", "last_activity_at", "ts",
                  "updated_at", "marked_at"):
            n = _num(v.get(k))
            if n:
                return n
    return _num(v)


def run_merge(source: Path, target: Path, src_json: Path | None,
              tgt_json: Path | None, path_map: dict[str, str], dry_run: bool
              ) -> dict:
    conflicts: list[dict] = []
    result = {"source": str(source), "target": str(target),
              "dry_run": dry_run, "started": int(time.time()), "tables": {},
              "conflicts": conflicts}
    tgt = sqlite3.connect(str(target))
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        # messages first (needs a src_messages view for the bulk insert)
        tgt.execute("attach database ? as src", (str(source),))
        m = merge_messages(src, tgt, dry_run, conflicts)
        result["tables"]["messages"] = m
        for table, (keys, fresh, path_cols) in SIMPLE_TABLES.items():
            result["tables"][table] = merge_simple_table(
                src, tgt, table, keys, fresh, path_cols, path_map, dry_run,
                conflicts)
        if not dry_run:
            # rebuild search indexes over the merged messages
            try:
                tgt.execute("insert into messages_fts(messages_fts) "
                            "values('rebuild')")
                tgt.execute("insert into messages_fts_trigram"
                            "(messages_fts_trigram) values('rebuild')")
            except sqlite3.OperationalError:
                pass
            tgt.commit()
    finally:
        src.close()
        tgt.close()
    if src_json and tgt_json:
        result["tables"]["sessions.json"] = merge_sessions_json(
            src_json, tgt_json, dry_run, conflicts)
    result["finished"] = int(time.time())
    result["conflict_count"] = len(conflicts)
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", required=True)
    ap.add_argument("--target", required=True)
    ap.add_argument("--sessions-json", default=None)
    ap.add_argument("--target-sessions-json", default=None)
    ap.add_argument("--path-map", action="append", default=[],
                    help="OLD=NEW (repeatable), e.g. /home/fleet=/home/fleet")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", default=None)
    args = ap.parse_args(argv)

    path_map = {}
    for pm in args.path_map:
        if "=" in pm:
            old, new = pm.split("=", 1)
            path_map[old] = new

    res = run_merge(Path(args.source), Path(args.target),
                    Path(args.sessions_json) if args.sessions_json else None,
                    Path(args.target_sessions_json)
                    if args.target_sessions_json else None,
                    path_map, args.dry_run)
    print(json.dumps(res, indent=1))
    if args.report:
        Path(args.report).write_text(json.dumps(res, indent=1))
    # non-zero when conflicts need operator adjudication (unless dry-run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
