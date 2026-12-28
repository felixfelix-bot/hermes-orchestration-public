#!/usr/bin/env python3
"""e1_collect_raw.py — one-shot collector: materialize the RAW inputs for the
E1 eval fixture into tests/fixtures/e1/raw/ (t_121f3021).

Read-only against live stores; writes ONLY into the repo fixture dir:
  raw/ledger_nonempty.jsonl   every garbage_ledger row with a non-empty reason
                              (deduped, with occurrence counts)
  raw/transcript_bodies.jsonl delivered assistant bodies from profile
                              transcript stores (candidates for the positive
                              class + the missed-garbage sweep), pre-cutoff,
                              deduped, deterministic stride sample
  raw/transcript_short.jsonl  short (1..200 chars) assistant bodies — the
                              degenerate class nothing catches today
  raw/body_recovery.json      ledger rows whose full body was recovered from
                              transcripts (verified longer versions)
  raw/PROVENANCE.json         input file hashes + row counts + collection date

Determinism contract: the BUILDER (e1_dataset.py) is pure over these files;
this collector only re-materializes them. Re-running the collector on a
changed live store changes the raw snapshot — that is the documented refresh
path, and the fixture + manifest get regenerated + re-reviewed together.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from e1_dataset import heuristic_context_dump, heuristic_truncation_midword  # noqa: E402

REPO = SCRIPT_DIR.parent.parent
FIX_DIR = REPO / "tests" / "fixtures" / "e1"
RAW_DIR = FIX_DIR / "raw"

# 2026-10-05T00:00Z — the measurement date on the card; everything is pre-cutoff
CUTOFF_EPOCH = 1791158400

# How many transcript bodies to materialize (deterministic stride sample; the
# builder samples down further with its own fixed seed).
MAX_TRANSCRIPT_BODIES = 3500
MAX_SHORT_BODIES = 400

# Force-include: any short body matching these markers is always dumped
# (hand-verified sweep rows pin some of them by sha256).
SHORT_MARKER_RES = (
    "Response truncated",
    "Operation interrupted",
    "REVIEWER-OK",
    "Approved. Task",
)

LEDGER_PATH = os.path.expanduser("~/.hermes/bot/garbage_ledger.jsonl")
PROFILE_GLOB = os.path.expanduser("~/.hermes/profiles/*/state.db")
# Retired-credential needles (id\tsecret, tab-separated, generated file).
# Read at collection time so no literal ever enters this repo; the snapshot
# must be scrubbed BEFORE hashing/dedup/sort so the pipeline stays deterministic.
NEEDLES_PATH = os.path.expanduser("~/.git-hooks/cred-needles.txt")
REDACT_PLACEHOLDER = "[REDACTED-credential]"

# Live-form Nostr secret class (bech32, 52+ payload chars = valid-length key).
# Broader than the needle table on purpose: transcripts legitimately QUOTE
# foreign nsec constants (e.g. a TEST_NSEC in a push-gate discussion), which
# the needle table does not know. Scrubbing the class keeps cred-gate green
# on push and keeps any live-form secret out of the committed snapshots.
# Public keys (npub1…) are public by design and are NOT touched.
_NSEC_CLASS_RE = re.compile(r"nsec1[0-9a-z]{6,}")

# Home/host path classes — SAME semantics as the fleet home-path gate
# (home-path-gate.conf, operator rule 2026-10-06: forward-fix only). Real
# transcript bodies embed /home/<user>/… paths and <user>-DQ05proplus host
# names verbatim; the gate blocks them as new literals, so the collector
# scrubs them BEFORE hashing/dedup. Path tails (the meaningful content)
# survive: /home/<u>/worktrees/t_x/review.md -> ~/worktrees/t_x/review.md.
_HOME_PATH_RES = (
    (re.compile(r"/home/[A-Za-z0-9_.-]+"), "~"),
    (re.compile(r"/Users/[A-Za-z0-9_.-]+"), "~"),
    (re.compile(r"[A-Za-z0-9_.-]+-DQ05proplus"), "<host>"),
)


def load_needles() -> list[str]:
    """Load retired-credential literals. FAILS CLOSED when the table is
    absent: the nsec1-class and home-path-class scrubbers do not depend on
    this table, but credential literals outside those classes (API keys,
    passwords) are only caught here. A missing table on a host that is about
    to snapshot real transcript bodies into a repo is an abort condition,
    not a shrug (D-115 review round 3: fail-open left a path for unscrubbed
    retired credentials to reach committed snapshots)."""
    out: list[str] = []
    try:
        with open(NEEDLES_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) >= 2 and len(parts[1]) >= 8:
                    out.append(parts[1])
    except OSError as exc:
        # Fail closed (see docstring): refuse to collect rather than snapshot
        # bodies whose retired-credential literals this host cannot scrub.
        print(f"e1_collect_raw: cred-needles table missing ({exc}) — "
              f"refusing to collect unscrubbable bodies", file=sys.stderr)
        raise SystemExit(2)
    return out


def scrub(text: str, needles: list[str]) -> str:
    for n in needles:
        if n in text:
            text = text.replace(n, REDACT_PLACEHOLDER)
    # Class-pattern passes after literal needles: catches live-form nsec1
    # constants and home/host paths the table cannot know.
    text = _NSEC_CLASS_RE.sub(REDACT_PLACEHOLDER, text)
    for rx, repl in _HOME_PATH_RES:
        text = rx.sub(repl, text)
    return text

_PINNED_RE = re.compile("|".join(re.escape(m) for m in SHORT_MARKER_RES))


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def ledger_key(reason: str, snippet: str) -> str:
    return hashlib.sha256((reason + "|" + (snippet or "")).encode()).hexdigest()[:16]


def collect_ledger() -> list[dict]:
    rows: list[dict] = []
    needles = load_needles()
    with open(LEDGER_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            # Pre-cutoff contract (docs/E1-DATASET-PROVENANCE.md): the transcript
            # query and the empty-row sampler both enforce ts < CUTOFF_EPOCH; the
            # ledger scan must too. Round 1 leaked 5 post-cutoff strike rows
            # (three of them German Laya-track reports from this very card —
            # self-referential contamination). ts may be absent; treat missing
            # ts as pre-cutoff only if the row predates the cutoff by its
            # first_in_window bookkeeping, else drop (fail-closed for unknowns
            # would drop the historical body of the ledger — instead we only
            # drop rows we can PROVE are post-cutoff, and the snapshot test
            # below fails if any provably-post-cutoff row survives).
            ts = r.get("ts")
            if isinstance(ts, (int, float)) and ts >= CUTOFF_EPOCH:
                continue
            if r.get("reason") not in ("empty", "empty_body"):
                # scrub snippets here too: keys are sha(reason|snippet), so
                # an unscrubbed home path inside a snippet would BOTH leak
                # into the snapshot AND pin the unscrubbed bytes forever.
                if r.get("snippet"):
                    r["snippet"] = scrub(r["snippet"], needles)
                rows.append(r)
    return rows


def dedupe_ledger(rows: list[dict]) -> list[dict]:
    """Collapse byte-identical strike events (e.g. one 'Klaus' event logged
    81x) keeping occurrence counts + first/last ts."""
    out: dict[str, dict] = {}
    for r in rows:
        key = ledger_key(r.get("reason", ""), r.get("snippet") or "")
        if key in out:
            out[key]["occurrences"] += 1
            out[key]["last_ts"] = max(out[key].get("last_ts", 0), r.get("ts", 0))
        else:
            e = dict(r)
            e["occurrences"] = 1
            e["last_ts"] = r.get("ts", 0)
            e["key"] = key
            out[key] = e
    return sorted(out.values(), key=lambda e: (e["reason"], e.get("ts", 0)))


def profile_dbs() -> list[str]:
    return sorted(glob.glob(PROFILE_GLOB))


def collect_transcripts() -> tuple[list[dict], list[dict]]:
    """Delivered assistant bodies: full-length + short, deduped by content.
    Returns the COMPLETE unique lists (no sampling here).
    Bodies are scrubbed of retired-credential literals (from the cred-gate
    needle table) BEFORE hashing/dedup, so no secret ever lands in the
    snapshot and hashes stay stable across refreshes."""
    needles = load_needles()
    bodies: dict[str, dict] = {}
    shorts: dict[str, dict] = {}
    for db in profile_dbs():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        except Exception:
            continue
        prof = db.split("/profiles/")[1].split("/")[0]
        try:
            cur = conn.execute(
                "SELECT content, token_count, timestamp FROM messages "
                "WHERE role='assistant' AND (compacted IS NULL OR compacted=0) "
                "AND timestamp < ? AND content IS NOT NULL AND LENGTH(content) > 0",
                (CUTOFF_EPOCH,))
            for content, tok, ts in cur:
                if not content.strip():
                    continue
                content = scrub(content, needles)
                h = hashlib.sha256(content.encode()).hexdigest()
                tgt = shorts if len(content) <= 200 else bodies
                if h in tgt:
                    tgt[h]["profiles"].append(prof)
                    continue
                tgt[h] = {"sha256": h, "profile": prof, "profiles": [prof],
                          "length": len(content), "token_count": int(tok or 0),
                          "ts": float(ts or 0), "content": content}
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    long_list = sorted(bodies.values(), key=lambda d: (d["length"], d["sha256"]))
    short_list = sorted(shorts.values(), key=lambda d: (d["length"], d["sha256"]))
    return long_list, short_list


def stride_sample(items: list[dict], cap: int, pinned_shas: set[str]) -> list[dict]:
    """Deterministic stride sample across the (pre-sorted) length distribution,
    force-including any row a sweep heuristic, marker, or overrides.json pin
    could reference (so a raw refresh can never orphan a pinned row)."""
    if len(items) <= cap:
        return items
    step = len(items) / cap
    keep = [items[int(i * step)] for i in range(cap)]
    keep_ids = {d["sha256"] for d in keep}
    for d in items:
        if d["sha256"] in keep_ids:
            continue
        if d["sha256"] in pinned_shas:
            keep.append(d)  # never orphan an overrides.json pin on refresh
            continue
        c = d["content"]
        if len(c) < 60:
            if _PINNED_RE.search(c):
                keep.append(d)
            continue
        if (heuristic_truncation_midword(c) or heuristic_context_dump(c)
                or _PINNED_RE.search(c)):
            keep.append(d)
    return sorted(keep, key=lambda d: (d["length"], d["sha256"]))


def recover_full_bodies(ledger_unique: list[dict],
                        long_bodies: list[dict]) -> list[dict]:
    """For each unique ledger row, look for a transcript body starting with
    the ledger snippet (the ledger snippet is the scrubbed head of the body)."""
    recovered = []
    by_prof: dict[str, list[dict]] = {}
    for b in long_bodies:
        by_prof.setdefault(b["profile"], []).append(b)
    for e in ledger_unique:
        sn = (e.get("snippet") or "").strip()
        if len(sn) < 30:
            continue
        prefix = sn[:50]
        for prof in sorted(by_prof):
            hit = next((b for b in by_prof[prof]
                        if b["content"].strip().startswith(prefix)), None)
            if hit:
                recovered.append({
                    "ledger_key": e["key"],
                    "reason": e.get("reason"),
                    "profile": prof,
                    "sha256": hit["sha256"],
                    "length": hit["length"],
                    "token_count": hit["token_count"],
                })
                break
    return recovered


def sample_empty_rows(n: int, seed: int = 20261005) -> list[dict]:
    """Deterministic sample of the ledger's reason=empty class (the 99.2%
    majority class), pre-cutoff: ts/provider/model/completion_tokens only —
    the body is the empty string by definition."""
    import random as _random
    rng = _random.Random(seed)
    rows = []
    with open(LEDGER_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("reason") == "empty" and (r.get("ts") or 0) < CUTOFF_EPOCH:
                rows.append({"ts": r.get("ts"), "provider": r.get("provider"),
                             "model": r.get("model"),
                             "completion_tokens": r.get("completion_tokens")})
    sample = rng.sample(rows, min(n, len(rows)))
    return sorted(sample, key=lambda x: x["ts"] or 0)


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default=str(RAW_DIR))
    args = ap.parse_args(argv)

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    # sweep pins from overrides.json must survive any re-sampling
    pinned_shas: set[str] = set()
    try:
        ov = json.loads((FIX_DIR / "overrides.json").read_text())
        pinned_shas = {p["sha256"] for p in ov.get("sweep", [])}
    except Exception:
        pass

    ledger_rows = collect_ledger()
    ledger_unique = dedupe_ledger(ledger_rows)
    long_bodies, short_bodies = collect_transcripts()
    # recovery runs over the FULL unique list (before sampling)
    recovery = recover_full_bodies(ledger_unique, long_bodies)
    long_dump = stride_sample(long_bodies, MAX_TRANSCRIPT_BODIES, pinned_shas)
    short_dump = stride_sample(short_bodies, MAX_SHORT_BODIES, pinned_shas)
    empty_rows = sample_empty_rows(60)

    def dump_jsonl(path: Path, items: list[dict]) -> None:
        with open(path, "w", encoding="utf-8") as f:
            for it in items:
                f.write(json.dumps(it, ensure_ascii=False, sort_keys=True) + "\n")

    dump_jsonl(out / "ledger_nonempty.jsonl", ledger_unique)
    dump_jsonl(out / "transcript_bodies.jsonl", long_dump)
    dump_jsonl(out / "transcript_short.jsonl", short_dump)
    dump_jsonl(out / "empty_rows.jsonl", empty_rows)
    (out / "body_recovery.json").write_text(
        json.dumps(recovery, indent=1, sort_keys=True) + "\n", encoding="utf-8")

    provenance = {
        "collected_at": "2026-10-07",
        "cutoff_epoch": CUTOFF_EPOCH,
        "cutoff_human": "2026-10-05T00:00:00Z (card measurement date)",
        "scrub_needles": len(load_needles()),
        "ledger_path": scrub(LEDGER_PATH, []),  # ~-form; gate parity
        "ledger_rows_nonempty": len(ledger_rows),
        "ledger_rows_unique": len(ledger_unique),
        "ledger_reason_histogram": dict(Counter(
            e["reason"] for e in ledger_unique)),
        "transcript_dbs": len(profile_dbs()),
        "transcript_bodies_unique": len(long_bodies),
        "transcript_bodies_dumped": len(long_dump),
        "transcript_short_unique": len(short_bodies),
        "transcript_short_dumped": len(short_dump),
        "bodies_recovered_for_ledger_rows": len(recovery),
        "inputs": {
            p.name: sha256_bytes(p.read_bytes())
            for p in sorted(out.glob("*.jsonl"))
        },
    }
    (out / "PROVENANCE.json").write_text(
        json.dumps(provenance, indent=1, sort_keys=True) + "\n", encoding="utf-8")

    print(json.dumps(provenance, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
