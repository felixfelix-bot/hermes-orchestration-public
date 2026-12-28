#!/usr/bin/env python3
"""backlog_disposition.py — READ-ONLY four-class kanban backlog classifier.

The fleet has thousands of *active* cards (status in ready/blocked/todo/triage/
scheduled) spread over ~185 board DBs. Treating that as one heap is wrong: the
scan already separates four classes that each need a different verdict:

  A. STALE STATUS      — ``blocked`` but a run COMPLETED and ``result`` is set.
                         Work is done; the status column lies. Re-derive the
                         evidence from ``task_runs.outcome`` + the merged SHA /
                         closed PR the result names — a self-report is not proof.
                         Split into A1 (a run completed → RECONCILE-STATUS,
                         mechanical) and A2 (no completed run → the only signal
                         is the card's own ``result`` column → NEEDS-OPERATOR,
                         verify first; never bulk-reconcile A2).
  B. TRUE DUPLICATES   — active groups with the same normalised title OR the
                         same ``idempotency_key`` AND a second signal. Title
                         match alone is NOT proof (the same title can be a
                         legitimate recurring job), so a title-only group is
                         proposed only when it also shares a target/PR id, has
                         no distinct artifact and has overlapping age. Verdict:
                         KEEP the canonical, SUPERSEDE the rest.
  C. GENERATOR SPAM    — the historical root cause. One board holds the same
                         card 35-51 times because a creator re-mints it. Detected
                         by masking digit-runs to ``N`` and counting the pattern
                         per board. Verdict: NEEDS-OPERATOR (fix the generator —
                         a ``--idempotency-key`` exists and is unused).
  D. GENUINELY STALE   — ready > 24 h and every ``triage`` card. A keep / defer /
                         close call per card; the operator's, not the worker's.
                         Verdict: NEEDS-OPERATOR (this tool only lists them).

Nothing here mutates a board. Every DB is opened ``file:<path>?mode=ro`` (URI
mode) and outputs are written to *files*, never to the DBs. The tool emits a
machine-readable inventory plus a human proposal the operator can approve or
strike line by line. It EXTENDS the existing fleet tooling
(``card_hygiene_tripwire``, ``decomposer_backlog_sweep``, ``ready_task_classify``,
``blocked_recheck``) rather than replacing it.

Usage:
  backlog_disposition.py [--boards-dir DIR] [--json-out PATH] [--md-out PATH]
                         [--now EPOCH] [--md-limit N] [--spam-min N]
                         [--dup-min-title N] [--overlap-days N]
                         [--board SLUG ...] [--json] [--no-write]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import glob
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

TOOL = "scripts/kanban/backlog_disposition.py"
REPO_ROOT = Path(__file__).resolve().parents[2]

# The five statuses the backlog scan counts as ACTIVE. Anything non-terminal and
# not in this tuple is reported under "other" so it is never silently dropped.
ACTIVE_STATUSES = ("ready", "blocked", "todo", "triage", "scheduled")
TERMINAL_STATUSES = ("done", "archived", "cancelled", "completed")

AGE_BUCKETS = ("<1h", "1-24h", "1-3d", "3-7d", "7-30d", ">30d")
DAY = 86400.0

DEFAULT_SPAM_MIN = 3          # copies of one masked pattern before it is "spam"
DEFAULT_DUP_MIN_TITLE = 12    # ignore very short titles when grouping duplicates
DEFAULT_OVERLAP_DAYS = 30     # age spread within which dup cards "overlap"
DEFAULT_MD_LIMIT = 1000       # lines per class list in the markdown proposal
STALE_READY_HOURS = 24

# run outcomes that count as "the work completed"
COMPLETED_OUTCOMES = ("completed", "success", "done")

_PR_REF = re.compile(r"(?:#|/pull/|pull/|/issues/|issues/)(\d{1,7})")
_SHA = re.compile(r"\b[0-9a-f]{7,40}\b")
_URL = re.compile(r"https?://[^\s)\]>'\"]+")
_HEX_ONLY = re.compile(r"^[0-9a-f]+$")


# --------------------------------------------------------------------------- #
# paths / read-only access
# --------------------------------------------------------------------------- #
def _resolve_hermes() -> Path:
    """Resolve the Hermes data root, tolerating HERMES_HOME pointing at a profile.

    Mirrors gate_engine._resolve_hermes: a profile dir would otherwise send the
    boards dir to the wrong place (the 'gate never fires' bug).
    """
    env = os.environ.get("HERMES_HOME")
    if env:
        p = Path(env).expanduser()
        if "profiles" in p.parts:
            i = p.parts.index("profiles")
            return Path(*p.parts[:i]) if i else Path(os.sep)
        return p
    return Path(os.path.expanduser("~/.hermes"))


def default_boards_dir() -> Path:
    return _resolve_hermes() / "kanban" / "boards"


def open_ro(db) -> sqlite3.Connection:
    """Open a board DB strictly read-only (URI mode)."""
    return sqlite3.connect(f"file:{Path(db)}?mode=ro", uri=True)


def _has_table(conn, name) -> bool:
    try:
        return conn.execute(
            "select 1 from sqlite_master where type='table' and name=?",
            (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def _cols(conn, table) -> set:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


# --------------------------------------------------------------------------- #
# small helpers (deterministic, no clocks beyond the passed `now`)
# --------------------------------------------------------------------------- #
def _to_epoch(v):
    if v is None:
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        pass
    try:
        return _dt.datetime.fromisoformat(
            str(v).strip().replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _norm(text: str) -> str:
    """Collapse whitespace + lowercase. Deterministic group/pattern key base."""
    return " ".join((text or "").split()).lower()


def _pattern(title: str) -> str:
    """Mask every digit-run to ``N`` so a re-minted card collapses to one key."""
    return re.sub(r"\d+", "N", _norm(title))


def _targets(title: str) -> list:
    """The target ids a card names: explicit ``#NNN`` refs when present, else
    bare numbers with time/size/money units stripped (``7d``, ``10m``, ``$1.2``,
    ``37k`` are not targets)."""
    t = title or ""
    refs = re.findall(r"#(\d{1,7})\b", t)
    if refs:
        return sorted(set(refs))
    return sorted(set(re.findall(r"(?<![$\w])(\d{1,6})(?![A-Za-z%])", t)))


def _refs(text) -> list:
    """Extract the target refs a card names: URLs, PR/issue ids, SHAs."""
    t = text or ""
    out = set(_URL.findall(t))
    for n in _PR_REF.findall(t):
        out.add("#" + n)
    for h in _SHA.findall(t):
        if len(h) == 40 or (len(h) >= 12 and _HEX_ONLY.match(h)) \
                or (len(h) >= 7 and re.search(r"[a-f]", h) and re.search(r"\d", h)):
            out.add(h)
    return sorted(out)


def age_days(created_at, now) -> float | None:
    ts = _to_epoch(created_at)
    if not ts:
        return None
    return (float(now) - ts) / DAY


def bucket_of(days) -> str:
    if days is None:
        return ">30d"
    if days < 1 / 24.0:
        return "<1h"
    if days < 1:
        return "1-24h"
    if days < 3:
        return "1-3d"
    if days < 7:
        return "3-7d"
    if days < 30:
        return "7-30d"
    return ">30d"


def _empty_buckets() -> dict:
    return {b: 0 for b in AGE_BUCKETS}


def _card(conn, tid, cols) -> dict:
    """Fetch the disposition-relevant fields for one card."""
    sel = ["id", "coalesce(status,'')", "coalesce(title,'')",
           "coalesce(created_by,'')", "created_at"]
    sel.append("completed_at" if "completed_at" in cols else "NULL")
    sel.append("coalesce(result,'')" if "result" in cols else "''")
    sel.append("coalesce(idempotency_key,'')" if "idempotency_key" in cols else "''")
    sel.append("coalesce(block_kind,'')" if "block_kind" in cols else "''")
    sel.append("coalesce(worker_pid,0)" if "worker_pid" in cols else "0")
    sel.append("coalesce(urgency,'')" if "urgency" in cols else "''")
    sel.append("coalesce(body,'')" if "body" in cols else "''")
    row = conn.execute(
        f"select {','.join(sel)} from tasks where id=?", (tid,)).fetchone()
    if not row:
        return {}
    (tid, status, title, created_by, created_at, completed_at, result, idem,
     block_kind, worker_pid, urgency, body) = row
    return {"id": tid, "status": status, "title": title,
            "created_by": created_by, "created_at": created_at,
            "completed_at": completed_at,
            "result": result, "idempotency_key": idem, "block_kind": block_kind,
            "worker_pid": worker_pid, "urgency": urgency, "body": body}


def _attach_count(conn, tid) -> int:
    if not _has_table(conn, "task_attachments"):
        return 0
    try:
        return conn.execute(
            "select count(*) from task_attachments where task_id=?",
            (tid,)).fetchone()[0]
    except sqlite3.Error:
        return 0


# --------------------------------------------------------------------------- #
# class A — stale status
# --------------------------------------------------------------------------- #
def _class_a(conn, board, cols, cards) -> list:
    if not {"status", "completed_at", "result"} <= cols:
        return []
    try:
        rows = conn.execute(
            "select id from tasks where status='blocked' "
            "and completed_at is not null and result is not null "
            "and length(trim(result))>0").fetchall()
    except sqlite3.Error:
        return []
    out = []
    has_runs = _has_table(conn, "task_runs")
    for (tid,) in rows:
        card = _card(conn, tid, cols)
        if not card:
            continue
        runs = []
        if has_runs:
            try:
                runs = conn.execute(
                    "select coalesce(outcome,''), coalesce(summary,''), "
                    "coalesce(metadata,''), ended_at from task_runs "
                    "where task_id=? order by id", (tid,)).fetchall()
            except sqlite3.Error:
                runs = []
        completed_runs = [r for r in runs if r[0] in COMPLETED_OUTCOMES]
        latest = runs[-1] if runs else None
        refs = set(_refs(card["result"]))
        for r in runs:
            refs |= set(_refs(r[1]))
            refs |= set(_refs(r[2]))
        self_report_only = len(completed_runs) == 0
        out.append({
            "board": board, "id": tid, "title": card["title"],
            "status": card["status"], "completed_at": card["completed_at"],
            "result_len": len(card["result"]),
            "runs": len(runs),
            "completed_run_count": len(completed_runs),
            "latest_run_outcome": (latest[0] if latest else None),
            "latest_run_ended_at": (latest[3] if latest else None),
            "refs": sorted(refs),
            "self_report_only": self_report_only,
            # A card's own `result` column is a self-report, not evidence: only a
            # completed task_runs.outcome makes the reconciliation mechanical.
            # Without one, the card must NOT be proposed for bulk reconciliation.
            "recommendation": ("NEEDS-OPERATOR" if self_report_only
                               else "RECONCILE-STATUS"),
            "recommendation_reason": (
                "no completed task_runs.outcome — the only 'done' signal is the "
                "card's own result column; verify before reconciling"
                if self_report_only else
                "a task_runs run completed; re-derive the named SHA/PR and "
                "confirm it on the default branch before completing"),
        })
    out.sort(key=lambda c: (c["board"], c["id"]))
    return out


# --------------------------------------------------------------------------- #
# class B — true duplicates
# --------------------------------------------------------------------------- #
def _class_b(records, *, dup_min_title, overlap_days):
    """records: list of per-card dicts (active cards, with board + refs)."""
    groups = []
    seen_sets = set()

    def _emit(members, signal, reason):
        members = sorted(members, key=lambda c: (_to_epoch(c["created_at"]) or 0,
                                                 c["id"]))
        canonical = members[0]
        others = [m["id"] for m in members[1:]]
        key = "|".join(sorted(m["id"] for m in members))
        if key in seen_sets:
            return
        seen_sets.add(key)
        groups.append({
            "board": members[0]["board"],
            "key": _norm(members[0]["title"]),
            "signal": signal,
            "reason": reason,
            "size": len(members),
            "canonical": canonical["id"],
            "canonical_title": canonical["title"],
            "supersede": others,
            "created_span_days": round(
                ((_to_epoch(members[-1]["created_at"]) or 0)
                 - (_to_epoch(canonical["created_at"]) or 0)) / DAY, 1),
            "members": [m["id"] for m in members],
            "recommendation": "SUPERSEDE",
        })

    def _qualifies(members):
        """(qualifies, signal, reason) for a same-title/-key group."""
        idems = {m["idempotency_key"] for m in members}
        if len(idems) == 1 and next(iter(idems)):
            return True, "same_idempotency_key", "identical idempotency_key"
        ref_sets = [set(m["refs"]) for m in members]
        shared = set.intersection(*ref_sets) if ref_sets else set()
        same_target = bool(shared)
        distinct_artifacts = sum(
            1 for m in members if m["result"].strip() or m["attach_count"] > 0)
        ts = [_to_epoch(m["created_at"]) or 0 for m in members]
        overlap = (max(ts) - min(ts)) <= overlap_days * DAY
        if same_target and distinct_artifacts <= 1 and overlap:
            return True, "same_target", (
                f"shared target {sorted(shared)}; no distinct artifact; "
                f"age overlap <= {overlap_days}d")
        reasons = []
        if not same_target:
            reasons.append("no shared target/PR id")
        if distinct_artifacts > 1:
            reasons.append(f"{distinct_artifacts} distinct artifacts")
        if not overlap:
            reasons.append(f"age span > {overlap_days}d")
        return False, "title_only", "; ".join(reasons) or "single signal"

    rejected = []

    # (1) identical non-empty idempotency_key -> strong signal by construction
    by_idem = {}
    for c in records:
        if c["idempotency_key"]:
            by_idem.setdefault(c["idempotency_key"], []).append(c)
    for _k, members in sorted(by_idem.items()):
        if len(members) >= 2:
            _emit(members, "same_idempotency_key", "identical idempotency_key")

    # (2) same normalised title -> only when a second signal holds
    by_title = {}
    for c in records:
        k = _norm(c["title"])
        if len(k) >= dup_min_title:
            by_title.setdefault(k, []).append(c)
    for k, members in sorted(by_title.items()):
        if len(members) < 2:
            continue
        ok, signal, reason = _qualifies(members)
        if ok:
            _emit(members, signal, reason)
        else:
            rejected.append({"key": k, "signal": signal, "reason": reason,
                             "members": sorted(m["id"] for m in members),
                             "board": members[0]["board"]})

    groups.sort(key=lambda g: (g["board"], g["key"]))
    rejected.sort(key=lambda r: (r["board"], r["key"]))
    return groups, rejected


# --------------------------------------------------------------------------- #
# class C — generator spam
# --------------------------------------------------------------------------- #
def _class_c(records, generators, *, spam_min, min_len=10):
    by_pat = {}
    for c in records:
        p = _pattern(c["title"])
        if len(p) >= min_len:
            by_pat.setdefault((c["board"], p), []).append(c)
    patterns = []
    for (board, pattern), members in sorted(by_pat.items()):
        if len(members) < spam_min:
            continue
        members = sorted(members, key=lambda m: m["id"])
        targets = sorted({n for m in members for n in _targets(m["title"])})
        patterns.append({
            "board": board, "pattern": pattern, "count": len(members),
            "targets": targets,
            "copies_per_target": (round(len(members) / len(targets), 1)
                                  if targets else len(members)),
            "sample_ids": [m["id"] for m in members[:5]],
            "created_by": sorted({m["created_by"] for m in members
                                  if m["created_by"]}),
            "has_idempotency_key": any(m["idempotency_key"] for m in members),
            "recommendation": "NEEDS-OPERATOR",
            "action": ("fix the creator to stamp --idempotency-key; then the "
                       "duplicates in class B stop reappearing"),
        })
    patterns.sort(key=lambda p: (-p["count"], p["board"], p["pattern"]))
    return patterns, generators


def _generators(conn, cols, records, board) -> dict:
    """Per-'created_by' footprint over the active cards of one board."""
    out = {}
    for c in records:
        cb = c["created_by"] or "(unknown)"
        g = out.setdefault(cb, {"created_by": cb, "active_cards": 0,
                                "with_idempotency_key": 0, "boards": set()})
        g["active_cards"] += 1
        if c["idempotency_key"]:
            g["with_idempotency_key"] += 1
        g["boards"].add(board)
    return out


# --------------------------------------------------------------------------- #
# main scan
# --------------------------------------------------------------------------- #
def classify(boards_dir=None, *, now=None, board_filter=None,
             spam_min=DEFAULT_SPAM_MIN, dup_min_title=DEFAULT_DUP_MIN_TITLE,
             overlap_days=DEFAULT_OVERLAP_DAYS) -> dict:
    """Read-only classify every board under `boards_dir`. Returns the report."""
    boards_dir = Path(boards_dir) if boards_dir else default_boards_dir()
    now = float(now if now is not None else _dt.datetime.now(
        _dt.timezone.utc).timestamp())
    filt = set(board_filter) if board_filter else None

    per_board = {}
    status_all = {}
    totals = {"cards": 0, "active": 0, "terminal": 0, "other": 0}
    buckets_all = _empty_buckets()
    buckets_ready = _empty_buckets()
    buckets_triage = _empty_buckets()
    a_cards, b_groups_all, b_rejected_all = [], [], []
    c_patterns_all = []
    d_ready, d_triage = [], []
    gen_all = {}

    for db in sorted(glob.glob(str(boards_dir / "*/kanban.db"))):
        board = Path(db).parent.name
        if filt is not None and board not in filt:
            continue
        try:
            conn = open_ro(db)
        except sqlite3.Error:
            continue
        try:
            if not _has_table(conn, "tasks"):
                continue
            cols = _cols(conn, "tasks")
            if "status" not in cols:
                continue
            st = dict(conn.execute(
                "select coalesce(status,''), count(*) from tasks group by 1"))
            active = sum(n for s, n in st.items() if s in ACTIVE_STATUSES)
            terminal = sum(n for s, n in st.items() if s in TERMINAL_STATUSES)
            other = sum(n for s, n in st.items()
                        if s not in ACTIVE_STATUSES and s not in TERMINAL_STATUSES)
            for s, n in st.items():
                status_all[s] = status_all.get(s, 0) + n
            totals["cards"] += active + terminal + other
            totals["active"] += active
            totals["terminal"] += terminal
            totals["other"] += other

            marks = ",".join("?" for _ in ACTIVE_STATUSES)
            sel = ["id", "coalesce(status,'')", "coalesce(title,'')",
                   "coalesce(created_by,'')", "created_at"]
            sel.append("coalesce(result,'')" if "result" in cols else "''")
            sel.append("coalesce(idempotency_key,'')"
                       if "idempotency_key" in cols else "''")
            sel.append("coalesce(block_kind,'')" if "block_kind" in cols else "''")
            sel.append("coalesce(worker_pid,0)" if "worker_pid" in cols else "0")
            sel.append("coalesce(urgency,'')" if "urgency" in cols else "''")
            sel.append("coalesce(body,'')" if "body" in cols else "''")
            try:
                rows = conn.execute(
                    f"select {','.join(sel)} from tasks where status in ({marks})",
                    ACTIVE_STATUSES).fetchall()
            except sqlite3.Error:
                rows = []

            records = []
            bbuckets = _empty_buckets()
            for (tid, status, title, created_by, created_at, result, idem,
                 block_kind, worker_pid, urgency, body) in rows:
                days = age_days(created_at, now)
                bk = bucket_of(days)
                bbuckets[bk] += 1
                buckets_all[bk] += 1
                if status == "ready":
                    buckets_ready[bk] += 1
                if status == "triage":
                    buckets_triage[bk] += 1
                records.append({
                    "board": board, "id": tid, "status": status, "title": title,
                    "created_by": created_by, "created_at": created_at,
                    "days": days, "result": result, "idempotency_key": idem,
                    "block_kind": block_kind, "worker_pid": worker_pid,
                    "urgency": urgency,
                    "refs": _refs(f"{title}\n{body}\n{result}"),
                    "attach_count": _attach_count(conn, tid),
                })

            a = _class_a(conn, board, cols, records)
            gens = _generators(conn, cols, records, board)
            for cb, g in gens.items():
                agg = gen_all.setdefault(cb, {
                    "created_by": cb, "active_cards": 0,
                    "with_idempotency_key": 0, "boards": set()})
                agg["active_cards"] += g["active_cards"]
                agg["with_idempotency_key"] += g["with_idempotency_key"]
                agg["boards"] |= g["boards"]

            d_ready_b = [c for c in records
                         if c["status"] == "ready"
                         and (c["days"] is None or c["days"] > STALE_READY_HOURS / 24.0)]
            d_triage_b = [c for c in records if c["status"] == "triage"]
        finally:
            conn.close()

        b_groups, b_rejected = _class_b(records, dup_min_title=dup_min_title,
                                        overlap_days=overlap_days)
        pats, _ = _class_c(records, gens, spam_min=spam_min)

        a_cards += a
        b_groups_all += b_groups
        b_rejected_all += b_rejected
        c_patterns_all += pats
        d_ready += d_ready_b
        d_triage += d_triage_b

        per_board[board] = {
            "statuses": st, "active": active, "terminal": terminal,
            "other": other, "age_buckets": bbuckets,
            "classes": {
                "A": len({c["id"] for c in a}),
                "B": sum(1 for g in b_groups),
                "C": sum(p["count"] for p in pats),
                "D": len(d_ready_b) + len(d_triage_b),
            },
        }

    # ---- assemble class outputs ----
    d_ready.sort(key=lambda c: (c["board"], -(c["days"] or 0), c["id"]))
    d_triage.sort(key=lambda c: (c["board"], -(c["days"] or 0), c["id"]))
    b_groups_all.sort(key=lambda g: (g["board"], g["key"]))
    b_rejected_all.sort(key=lambda r: (r["board"], r["key"]))
    c_patterns_all.sort(key=lambda p: (-p["count"], p["board"], p["pattern"]))
    a_cards.sort(key=lambda c: (c["board"], c["id"]))

    # Cross-link C -> B: how many duplicate groups each generator pattern
    # explains. This is what makes "fix the generator" the load-bearing action
    # (cleanup without it just refills class B).
    b_by_board_pat = {}
    for g in b_groups_all:
        b_by_board_pat[(g["board"], _pattern(g["canonical_title"]))] = \
            b_by_board_pat.get((g["board"], _pattern(g["canonical_title"])), 0) + 1
    for p in c_patterns_all:
        p["duplicate_groups"] = b_by_board_pat.get((p["board"], p["pattern"]), 0)

    generators = []
    for cb, g in gen_all.items():
        generators.append({
            "created_by": cb, "active_cards": g["active_cards"],
            "with_idempotency_key": g["with_idempotency_key"],
            "boards": len(g["boards"]),
            "stamps_keys": g["with_idempotency_key"] > 0,
            "unkeyed": g["with_idempotency_key"] == 0,
            "recommendation": ("NEEDS-OPERATOR" if g["with_idempotency_key"] == 0
                               and g["active_cards"] >= spam_min else "ok"),
        })
    generators.sort(key=lambda g: (-g["active_cards"], g["created_by"]))

    top_boards = sorted(
        ((b, v["active"]) for b, v in per_board.items()),
        key=lambda x: (-x[1], x[0]))[:20]

    def _dcards(lst):
        return [{"board": c["board"], "id": c["id"], "status": c["status"],
                 "title": c["title"],
                 "age_days": (round(c["days"], 1) if c["days"] is not None
                              else None),
                 "created_by": c["created_by"], "block_kind": c["block_kind"],
                 "urgency": c["urgency"], "recommendation": "NEEDS-OPERATOR",
                 "verdict": "?"} for c in lst]

    return {
        "tool": TOOL,
        "mode": "read-only",
        "generated_at": _dt.datetime.fromtimestamp(
            now, _dt.timezone.utc).isoformat(timespec="seconds"),
        "boards_dir": str(boards_dir),
        "params": {"spam_min": spam_min, "dup_min_title": dup_min_title,
                   "overlap_days": overlap_days,
                   "stale_ready_hours": STALE_READY_HOURS},
        "active_statuses": list(ACTIVE_STATUSES),
        "terminal_statuses": list(TERMINAL_STATUSES),
        "totals": {**totals, "by_status": dict(sorted(status_all.items())),
                   "boards_scanned": len(per_board)},
        "age_buckets": {"all_active": buckets_all, "ready": buckets_ready,
                        "triage": buckets_triage},
        "boards": per_board,
        "top_boards": [{"board": b, "active": n} for b, n in top_boards],
        "classes": {
            "A_stale_status": {
                "count": len(a_cards),
                "evidence_backed_count": sum(
                    1 for c in a_cards if not c["self_report_only"]),
                "verify_first_count": sum(
                    1 for c in a_cards if c["self_report_only"]),
                "cards": a_cards,
                "recommendation": "RECONCILE-STATUS",
                "definition": ("status='blocked' AND completed_at IS NOT NULL "
                               "AND result IS NOT NULL; evidence re-derived "
                               "from task_runs.outcome + named SHA/PR. Cards "
                               "with no completed run are self-report-only and "
                               "are NOT proposed for bulk reconciliation."),
            },
            "B_true_duplicates": {
                "groups_count": len(b_groups_all),
                "cards": sum(g["size"] for g in b_groups_all),
                "groups": b_groups_all,
                "rejected_single_signal": b_rejected_all,
                "recommendation": "KEEP canonical / SUPERSEDE the rest",
                "definition": ("same normalised title OR same idempotency_key "
                               "AND a second signal (shared target, no distinct "
                               "artifact, overlapping age); title alone is not "
                               "proof"),
            },
            "C_generator_spam": {
                "patterns_count": len(c_patterns_all),
                "cards": sum(p["count"] for p in c_patterns_all),
                "patterns": c_patterns_all, "generators": generators,
                "recommendation": "NEEDS-OPERATOR (fix the generator)",
                "definition": ("digit-runs masked to N; a board pattern "
                               f"repeated >= spam_min times is generator spam"),
            },
            "D_genuinely_stale": {
                "ready_stale_count": len(d_ready),
                "triage_count": len(d_triage),
                "ready_stale": _dcards(d_ready),
                "triage": _dcards(d_triage),
                "age_buckets": {"ready": buckets_ready, "triage": buckets_triage},
                "recommendation": "NEEDS-OPERATOR (keep / defer / close per card)",
                "definition": (f"ready older than {STALE_READY_HOURS}h + every "
                               "triage card"),
            },
        },
    }


# --------------------------------------------------------------------------- #
# markdown
# --------------------------------------------------------------------------- #
def _plain(s) -> str:
    """Neutralise inline-code markers in generated cells.

    The repo pre-commit hook scans markdown for credential-shaped backticked
    tokens (`` `[^`]{6,}` ``) whenever the file has a table row containing the
    word 'credential'. Card titles are arbitrary text and can carry both, so the
    generated proposal emits NO inline backticks: commands live in fenced code
    blocks, prose and cells stay plain.
    """
    return str(s).replace("`", "")


def _tbl(rows, headers):
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(_plain(x).replace("|", "\\|") for x in r) + " |")
    return "\n".join(out)


def _cut(lst, limit):
    if len(lst) <= limit:
        return lst, 0
    return lst[:limit], len(lst) - limit


def render_markdown(rep, *, limit=DEFAULT_MD_LIMIT) -> str:
    t = rep["totals"]
    c = rep["classes"]
    a, b, cc, d = (c["A_stale_status"], c["B_true_duplicates"],
                   c["C_generator_spam"], c["D_genuinely_stale"])
    out = []
    out.append("# Kanban backlog disposition — operator decision list")
    out.append("")
    out.append(f"*Generated {rep['generated_at']} by `{rep['tool']}` "
               f"(**{rep['mode']}** — no card was touched).*")
    out.append("")
    out.append("This is a **PROPOSAL**. Nothing has been closed, archived, "
               "unblocked or superseded. Approve or strike individual lines.")
    out.append("")
    out.append("## Baseline")
    out.append("")
    out.append(f"- Board DBs scanned: **{t['boards_scanned']}**")
    out.append(f"- Cards total: **{t['cards']}** — active **{t['active']}**, "
               f"terminal **{t['terminal']}**, other **{t['other']}**")
    out.append(f"- Active = status in {rep['active_statuses']}")
    out.append("- By status: " + ", ".join(
        f"{k} {v}" for k, v in t["by_status"].items()))
    ab = rep["age_buckets"]["all_active"]
    out.append("- Active age buckets: " + ", ".join(
        f"{k} {ab[k]}" for k in AGE_BUCKETS))
    out.append("")
    out.append("Top boards by active backlog: " + ", ".join(
        f"{x['board']} {x['active']}" for x in rep["top_boards"][:12]))
    out.append("")
    out.append("## Verdict summary")
    out.append("")
    out.append(_tbl([
        ["A. Stale status",
         f"{a['count']} ({a['evidence_backed_count']} ev / "
         f"{a['verify_first_count']} verify)",
         "RECONCILE-STATUS", "blocked + completed_at + result set"],
        ["B. True duplicates", f"{b['groups_count']} groups / {b['cards']} cards",
         "KEEP + SUPERSEDE", "same title/key AND a second signal"],
        ["C. Generator spam", f"{cc['patterns_count']} patterns / {cc['cards']} cards",
         "NEEDS-OPERATOR", "one creator, N copies (digits masked)"],
        ["D. Genuinely stale",
         f"{d['ready_stale_count']} ready>24h + {d['triage_count']} triage",
         "NEEDS-OPERATOR", "keep / defer / close per card"],
    ], ["Class", "Size", "Recommended verdict", "Detection"]))
    out.append("")

    # ---- A ----
    out.append("## A. Stale status — work is done, the status lies")
    out.append("")
    out.append(f"**{a['count']} cards. Recommended verdict: RECONCILE-STATUS** "
               "(mechanical, evidence-backed).")
    out.append("")
    out.append(f"Definition: {a['definition']}")
    out.append("")
    out.append(f"Split: **{a['evidence_backed_count']} evidence-backed** (a "
               f"task_runs run completed) → RECONCILE-STATUS; "
               f"**{a['verify_first_count']} self-report-only** (no completed "
               "run) → NEEDS-OPERATOR, verify before touching.")
    out.append("")

    def _arows(lst):
        return [[x["board"], x["id"], (x["title"] or "")[:60],
                 x["completed_run_count"], x["latest_run_outcome"] or "-",
                 ",".join(x["refs"][:3]) or "-", x["recommendation"]]
                for x in lst]

    out.append("### A1. evidence-backed — reconcile mechanically")
    out.append("")
    rows = _arows([x for x in a["cards"] if not x["self_report_only"]])
    shown, cut = _cut(rows, limit)
    out.append(_tbl(shown, ["board", "id", "title", "completed runs",
                            "latest outcome", "refs", "verdict"]) if rows
               else "_none_")
    if cut:
        out.append(f"\n… +{cut} more (see JSON classes.A_stale_status.cards).")
    out.append("")
    out.append("### A2. self-report-only — VERIFY FIRST, do not bulk-reconcile")
    out.append("")
    rows = _arows([x for x in a["cards"] if x["self_report_only"]])
    shown, cut = _cut(rows, limit)
    out.append(_tbl(shown, ["board", "id", "title", "completed runs",
                            "latest outcome", "refs", "verdict"]) if rows
               else "_none_")
    if cut:
        out.append(f"\n… +{cut} more (see JSON classes.A_stale_status.cards).")
    out.append("")

    # ---- B ----
    out.append("## B. True duplicates — KEEP canonical, SUPERSEDE the rest")
    out.append("")
    out.append(f"**{b['groups_count']} active groups / {b['cards']} cards. "
               "Recommended verdict: SUPERSEDE** (link supersedes, archive the "
               "copies — reversible).")
    out.append("")
    out.append(f"Definition: {b['definition']}")
    out.append("")
    rows = []
    for g in b["groups"]:
        rows.append([g["board"], g["canonical"],
                     (g["canonical_title"] or "")[:50], g["signal"], g["size"],
                     ", ".join(g["supersede"]),
                     f"{g['created_span_days']}d"])
    if rows:
        out.append(_tbl(rows, ["board", "canonical", "title", "second signal",
                               "size", "SUPERSEDE", "age span"]))
    else:
        out.append("_none_")
    if b["rejected_single_signal"]:
        out.append("")
        out.append(f"**Not proposed** — {len(b['rejected_single_signal'])} "
                   "same-title groups rejected for lacking a second signal "
                   "(title match alone is not proof of duplication):")
        out.append("")
        rrows = [[r["board"], (r["key"] or "")[:50], r["signal"], r["reason"],
                  ", ".join(r["members"])]
                 for r in b["rejected_single_signal"]]
        rshown, rcut = _cut(rrows, limit)
        out.append(_tbl(rshown, ["board", "title", "signal", "why rejected",
                                 "members"]))
        if rcut:
            out.append(f"\n… +{rcut} more (see JSON).")
    out.append("")

    # ---- C ----
    out.append("## C. Generator spam — the root cause, still minting")
    out.append("")
    out.append(f"**{cc['patterns_count']} patterns / {cc['cards']} cards. "
               "Recommended verdict: NEEDS-OPERATOR (fix the generator).**")
    out.append("")
    out.append(f"Definition: {cc['definition']}. A "
               "task.idempotency_key column and an --idempotency-key flag "
               "both already exist; the creators below do not use them, which "
               "is why class B reappears. **Cleanup without this fix just "
               "refills the backlog.**")
    out.append("")
    prows = [[p["count"], p["board"], p["pattern"][:60],
              ",".join(p["targets"][:6]) or "-", p["copies_per_target"],
              p.get("duplicate_groups", 0),
              "yes" if p["has_idempotency_key"] else "no"]
             for p in cc["patterns"]]
    pshown, pcut = _cut(prows, limit)
    out.append(_tbl(pshown, ["copies", "board", "pattern", "targets",
                             "copies/target", "B groups explained",
                             "idempotency key?"]))
    if pcut:
        out.append(f"\n… +{pcut} more (see JSON).")
    out.append("")
    out.append("Generators (active cards by created_by, fleet-wide):")
    out.append("")
    grows = [[g["created_by"], g["active_cards"], g["with_idempotency_key"],
              g["boards"], g["recommendation"]] for g in cc["generators"][:40]]
    out.append(_tbl(grows, ["created_by", "active cards", "with idem key",
                            "boards", "recommendation"]))
    out.append("")

    # ---- D ----
    out.append("## D. Genuinely stale work — operator keep / defer / close")
    out.append("")
    out.append(f"**{d['ready_stale_count']} ready >24h + {d['triage_count']} "
               "triage. Recommended verdict: NEEDS-OPERATOR** — one line per "
               "card; fill verdict with keep/defer/close.")
    out.append("")
    out.append(f"Definition: {d['definition']}.")
    out.append("")

    def _drows(lst):
        return [[x["board"], x["id"], (x["title"] or "")[:60], x["status"],
                 x["age_days"], x["created_by"], x["block_kind"] or "-",
                 x["verdict"]] for x in lst]

    out.append("### D1. ready older than 24 h (never dispatched)")
    out.append("")
    rows = _drows(d["ready_stale"])
    shown, cut = _cut(rows, limit)
    out.append(_tbl(shown, ["board", "id", "title", "status", "age_days",
                            "created_by", "block_kind", "verdict"]))
    if cut:
        out.append(f"\n… +{cut} more (see JSON).")
    out.append("")
    out.append("### D2. triage (needs specification or closure)")
    out.append("")
    rows = _drows(d["triage"])
    shown, cut = _cut(rows, limit)
    out.append(_tbl(shown, ["board", "id", "title", "status", "age_days",
                            "created_by", "block_kind", "verdict"]))
    if cut:
        out.append(f"\n… +{cut} more (see JSON).")
    out.append("")
    out.append("## How to act (after the operator edits this file)")
    out.append("")
    out.append("- A1: complete the card with its evidence, only after the named "
               "SHA/PR is confirmed on the default branch (see the "
               "kanban-stuck-task-triage skill).")
    out.append("- A2: **do not** bulk-reconcile — no run completed, so the only "
               "evidence is the card's own result column. Inspect each; if the "
               "work really landed, complete it, else re-open or close it.")
    out.append("- B: archive the dead copies via ready_task_classify.py "
               "--apply-supersede (keeps the earliest, links supersedes).")
    out.append("- C: add an idempotency key at the creator; no bulk action.")
    out.append("- D: per card — keep (leave), defer (comment a date), or close, "
               "for which the CLI verb is archive (not close).")
    out.append("")
    out.append("Command reference:")
    out.append("")
    out.append("```")
    out.append("hermes kanban --board <b> complete <id> --summary '<evidence>'")
    out.append("python3 scripts/fleet/ready_task_classify.py --apply-supersede")
    out.append("hermes kanban --board <b> archive <id>")
    out.append("```")
    out.append("")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------- #
# cli
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--boards-dir", default=str(default_boards_dir()))
    ap.add_argument("--json-out", default=str(
        REPO_ROOT / "state" / "kanban" / "backlog_inventory.json"))
    ap.add_argument("--md-out", default=str(
        REPO_ROOT / "docs" / "kanban" / "backlog_disposition.md"))
    ap.add_argument("--now", type=float, default=None)
    ap.add_argument("--md-limit", type=int, default=DEFAULT_MD_LIMIT)
    ap.add_argument("--spam-min", type=int, default=DEFAULT_SPAM_MIN)
    ap.add_argument("--dup-min-title", type=int, default=DEFAULT_DUP_MIN_TITLE)
    ap.add_argument("--overlap-days", type=int, default=DEFAULT_OVERLAP_DAYS)
    ap.add_argument("--board", action="append", dest="boards")
    ap.add_argument("--json", action="store_true", help="print JSON to stdout")
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv)

    rep = classify(args.boards_dir, now=args.now, board_filter=args.boards,
                   spam_min=args.spam_min, dup_min_title=args.dup_min_title,
                   overlap_days=args.overlap_days)
    md = render_markdown(rep, limit=args.md_limit)

    if args.json:
        print(json.dumps(rep, indent=1, sort_keys=True))
    else:
        t, c = rep["totals"], rep["classes"]
        print(f"[backlog-disposition] read-only: {t['boards_scanned']} boards, "
              f"{t['cards']} cards, {t['active']} active")
        print(f"  A stale-status     : {c['A_stale_status']['count']}")
        print(f"  B true-duplicates  : {c['B_true_duplicates']['groups_count']} "
              f"groups / {c['B_true_duplicates']['cards']} cards")
        print(f"  C generator-spam   : {c['C_generator_spam']['patterns_count']} "
              f"patterns / {c['C_generator_spam']['cards']} cards")
        print(f"  D genuinely-stale  : "
              f"{c['D_genuinely_stale']['ready_stale_count']} ready>24h + "
              f"{c['D_genuinely_stale']['triage_count']} triage")

    if not args.no_write:
        for path, body in ((args.json_out, json.dumps(rep, indent=1,
                                                     sort_keys=True)),
                           (args.md_out, md)):
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
            # stderr, not stdout: `--json` must leave stdout machine-parseable
            # (the "wrote ..." lines used to break `--json | jq`).
            print(f"wrote {p}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
