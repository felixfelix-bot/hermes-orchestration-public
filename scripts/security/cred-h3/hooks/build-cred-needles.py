#!/usr/bin/env python3
"""build-cred-needles.py — regenerate the fail-closed needle table for cred_gate.sh.

SOURCE OF TRUTH
  ~/secrets/cred-scan-rules.json   (mode 600; maintained by CRED-H2/H6 —
      each rule is {"id": str, "literal": str, "replacement": str})
  optional extras: ~/secrets/cred-needles-extra.txt
      one needle per line, either "id<TAB>literal" or a bare literal (auto id
      extra-<n>). Use this to add a NEW leaked literal before it is folded into
      the JSON, e.g. during a rotation.

OUTPUT
  ~/.git-hooks/cred-needles.txt    (mode 600, written atomically — ONLY with --install;
      a bare run writes ~/.git-hooks/cred-needles.txt.candidate and prints a masked
      DELTA, because regenerating this table is a fleet-wide POLICY change, not a
      refresh: t_3f2c9f1d finding 4, 2026-09-23)
  --check                          read-only: current / STALE + the same DELTA
      # cred-needles v1 — DO NOT EDIT (generated)
      # source=... count=N sha256=<sha of the sorted data lines>
      # excluded=M exclude_sha256=<sha of the sorted excluded ids>
      <id><TAB><literal>
      ...
  The count/sha header is what cred_gate.sh verifies before every scan, so a
  truncated or hand-edited table fails CLOSED instead of silently shrinking.

EXCLUSION POLICY (t_3f2c9f1d finding 4, 2026-09-23)
  ~/.git-hooks/cred-needles-exclude.txt   "<rule-id> TAB <owner-card> TAB <why>"
      Rule IDs only — never a literal — so this file IS versioned and reviewed
      (hooks/cred-needles-exclude.txt). An exclusion REMOVES one rule id from
      the enforced table: the fleet stops looking for it everywhere. It exists
      because a source rule can name a documentation/placeholder value (the
      all-zero key, an e2e fixture key) whose enforcement refuses legitimate
      content in unrelated repos and vendored third-party test vectors, while
      it recovers no leak. An exclusion row is announced on every generation and
      counted in the table header, and an id that is not in the source is warned
      about as inert. Removing a row here (and re-running --install) is how the
      policy is strengthened again.

Never prints a literal: only ids, lengths and sha256/12 fingerprints.

Exit 0 on success, 1 on refusal (existing table left untouched — the gate keeps
working with the last good table rather than being bricked).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from typing import NoReturn

RULES = os.path.expanduser("~/secrets/cred-scan-rules.json")
EXTRA = os.path.expanduser("~/secrets/cred-needles-extra.txt")
OUT = os.path.expanduser("~/.git-hooks/cred-needles.txt")
EXCLUDE = os.path.expanduser("~/.git-hooks/cred-needles-exclude.txt")
MIN_LEN = 8          # ignore absurdly short needles (they would match everything)
MAX_LEN = 512

# NON-DESTRUCTIVE BY DEFAULT (t_3f2c9f1d finding 4, 2026-09-23).
# Regenerating the table changes what the ENTIRE FLEET blocks, so a bare run is
# not a refresh — it is a policy change. Measured on this host before the change:
# the source JSON generated 37 rules while the deployed table held 30, and the 7
# extra `hexpriv_doc_20260920_*` documentation/e2e ids alone appear in 762 local
# files (738 under ~/worktrees, 24 under ~/reports) plus the 2026-09-22 H6
# re-scan's 2998 rows / 5623 occurrences in the local state.db transcripts.
# So: a bare run writes `<table>.candidate` and prints the DELTA (ids that would
# newly block, ids that would stop blocking, re-keyed ids); replacing the live
# table requires the explicit --install. Never regenerate blind on a live host.


def die(msg: str) -> NoReturn:
    print(f"build-cred-needles: REFUSING to write: {msg}", file=sys.stderr)
    sys.exit(1)


def fp(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def load_rules(path: str) -> list[tuple[str, str]]:
    if not os.path.exists(path):
        die(f"rule file not found: {path}")
    try:
        data = json.load(open(path))
    except Exception as exc:  # noqa: BLE001
        die(f"cannot parse {path}: {exc}")
    rules = data.get("rules") if isinstance(data, dict) else data
    if not isinstance(rules, list) or not rules:
        die(f"{path} has no 'rules' list")
    out = []
    for r in rules:
        if not isinstance(r, dict):
            die(f"{path}: rule is not an object: {type(r).__name__}")
        rid = str(r.get("id") or "").strip()
        lit = r.get("literal")
        if not rid or not isinstance(lit, str) or not lit:
            die(f"{path}: rule with missing id/literal ({rid!r})")
        out.append((rid, lit))
    return out


def load_extra(path: str) -> list[tuple[str, str]]:
    if not os.path.exists(path):
        return []
    out = []
    for i, raw in enumerate(open(path), 1):
        line = raw.rstrip("\n")
        if not line or line.lstrip().startswith("#"):
            continue
        if "\t" in line:
            rid, lit = line.split("\t", 1)
            out.append((rid.strip(), lit))
        else:
            out.append((f"extra-{i}", line))
    return out


def load_exclusions(path: str) -> list[tuple[str, str, str]]:
    """Read the exclusion policy: <rule-id> TAB <owner-card> TAB <why>.

    Rule IDs only — the file never holds a literal, which is what makes it
    versionable and reviewable. A malformed row is ignored with a warning (the
    safe direction: the id stays ENFORCED).
    """
    if not os.path.exists(path):
        return []
    out: list[tuple[str, str, str]] = []
    for i, raw in enumerate(open(path, errors="replace"), 1):
        line = raw.rstrip("\n")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        f = line.split("\t")
        if len(f) < 3 or not f[0].strip():
            print(f"build-cred-needles: WARNING: {path}:{i} needs 3 tab-separated "
                  f"fields (rule-id, owner-card, why) — ignored, id stays enforced",
                  file=sys.stderr)
            continue
        out.append((f[0].strip(), f[1].strip(), f[2].strip()))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rules", default=RULES)
    ap.add_argument("--extra", default=EXTRA)
    ap.add_argument("--exclude-file", default=EXCLUDE,
                    help="exclusion policy: <rule-id> TAB <owner-card> TAB <why> "
                         "(rule ids only; removes them from the enforced table)")
    ap.add_argument("--out", default=OUT)
    ap.add_argument("--check", action="store_true",
                    help="verify the existing table is current; do not write")
    ap.add_argument("--install", action="store_true",
                    help="replace the live table (a bare run writes <table>.candidate "
                         "and prints the delta instead — see the module docstring)")
    args = ap.parse_args()

    pairs = load_rules(args.rules) + load_extra(args.extra)

    seen_lit: dict[str, str] = {}
    seen_id: dict[str, str] = {}
    for rid, lit in pairs:
        if not (MIN_LEN <= len(lit) <= MAX_LEN):
            die(f"needle id={rid} length {len(lit)} outside [{MIN_LEN},{MAX_LEN}]")
        if "\n" in lit or "\r" in lit or "\t" in lit:
            die(f"needle id={rid} contains a tab/newline")
        if lit in seen_lit and seen_lit[lit] != rid:
            die(f"literal for id={rid} duplicates id={seen_lit[lit]}")
        if rid in seen_id and seen_id[rid] != lit:
            die(f"id={rid} defined twice with different literals")
        seen_lit[lit] = rid
        seen_id[rid] = lit

    # ---- exclusion policy (t_3f2c9f1d finding 4) -----------------------------
    # Applied AFTER the length/uniqueness validation, so an excluded rule is held
    # to exactly the same quality bar as an enforced one — the deployed table
    # simply does not carry it. Rule IDs only, hence versionable data.
    exclusions = load_exclusions(args.exclude_file)
    all_ids = {rid for rid, _ in pairs}
    applied = sorted({rid for rid, _card, _why in exclusions} & all_ids)
    for rid, card, _why in exclusions:
        if rid not in all_ids:
            print(f"build-cred-needles: WARNING: exclusion row for id={rid} ({card}) "
                  f"matches no rule in {args.rules} — inert", file=sys.stderr)
    if applied:
        drop = set(applied)
        pairs = [(rid, lit) for rid, lit in pairs if rid not in drop]

    pairs.sort(key=lambda p: p[0])
    data_lines = [f"{rid}\t{lit}" for rid, lit in pairs]
    count = len(data_lines)
    sha = hashlib.sha256(
        ("\n".join(sorted(data_lines)) + "\n").encode()
    ).hexdigest()

    excl_sha = fp("\n".join(applied) + "\n") if applied else fp("")
    header = [
        "# cred-needles v1 — DO NOT EDIT (generated by build-cred-needles.py)",
        f"# source={args.rules} generated_by={_gen_by(args.rules)} rules={count}",
        f"# count={count} sha256={sha}",
        f"# excluded={len(applied)} exclude_sha256={excl_sha}",
    ]
    body = "\n".join(header + data_lines) + "\n"

    # ---- masked report (never a literal, not even a prefix of one) -----------
    if applied:
        print(f"EXCLUDED ({len(applied)}) from the enforced table by "
              f"{os.path.basename(args.exclude_file)} — the fleet does NOT look for these:")
        for rid, card, why in sorted(exclusions):
            if rid in set(applied):
                print(f"  - id={rid:<28} card={card} — {why}")
    print(f"needle table: {count} literals")
    for rid, lit in pairs:
        print(f"  id={rid:<28} len={len(lit):<4} sha256/12={fp(lit)}")
    print(f"sha256={sha}")

    def current_ids(path: str) -> dict[str, tuple[int, str]]:
        """id -> (literal length, sha256/12) of the table at `path` (never a value)."""
        out: dict[str, tuple[int, str]] = {}
        if not os.path.exists(path):
            return out
        for raw in open(path, errors="replace"):
            if raw.startswith("#") or not raw.strip():
                continue
            line = raw.rstrip("\n")
            if "\t" not in line:
                continue
            rid, lit = line.split("\t", 1)
            out[rid] = (len(lit), fp(lit))
        return out

    def print_delta(path: str) -> None:
        cur = current_ids(path)
        new = [p for p in pairs if p[0] not in cur]
        gone = sorted(set(cur) - {p[0] for p in pairs})
        rekeyed = [p for p in pairs if p[0] in cur and cur[p[0]] != (len(p[1]), fp(p[1]))]
        base = os.path.basename(path)
        print(f"DELTA vs {base}: deployed={len(cur)} generated={count}")
        if new:
            print(f"  would NEWLY BLOCK ({len(new)}) — review each against the fleet policy before --install:")
            for rid, lit in sorted(new):
                print(f"    + id={rid:<28} len={len(lit):<4} sha256/12={fp(lit)}")
        if gone:
            print(f"  would STOP BLOCKING ({len(gone)}): {', '.join(gone)}")
        if rekeyed:
            print(f"  same id, DIFFERENT literal ({len(rekeyed)}) — a re-key of an existing policy:")
            for rid, lit in sorted(rekeyed):
                old = cur[rid]
                print(f"    ~ id={rid:<28} was len={old[0]}/sha={old[1]} now len={len(lit)}/sha={fp(lit)}")
        if not (new or gone or rekeyed):
            print("  no id-level change")
        if new or rekeyed:
            print("  Installing widens what the fleet refuses. Do it as a deliberate, "
                  "recorded policy change (README -> needle-table policy), never as a "
                  "silent refresh of a live host.")

    if args.check:
        if not os.path.exists(args.out):
            print("CHECK: table missing", file=sys.stderr)
            return 1
        if open(args.out).read() == body:
            print(f"CHECK: up to date (enforced={count}, excluded={len(applied)})")
            return 0
        print("CHECK: table is STALE vs source", file=sys.stderr)
        print_delta(args.out)
        return 1

    def write_table(path: str) -> None:
        outdir = os.path.dirname(path) or "."
        os.makedirs(outdir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=outdir, prefix=".cred-needles.")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(body)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except Exception:                                # noqa: BLE001
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    if not args.install:
        cand = args.out + ".candidate"
        write_table(cand)
        print_delta(args.out)
        print(f"wrote CANDIDATE {cand} (mode 600) — the live table {args.out} is UNCHANGED")
        print("  install it deliberately with --install (and say so in the report)")
        return 0

    write_table(args.out)
    print(f"wrote {args.out} (mode 600, --install)")
    return 0


def _gen_by(path: str) -> str:
    try:
        d = json.load(open(path))
        return str(d.get("generated_by", "?"))
    except Exception:                                    # noqa: BLE001
        return "?"


if __name__ == "__main__":
    sys.exit(main())
