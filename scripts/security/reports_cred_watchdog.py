#!/usr/bin/env python3
"""reports_cred_watchdog.py — no_agent watchdog for the ~/reports surface.

CANONICAL SOURCE (key-security t_69cab3aa)
------------------------------------------
This file is the source of record. It is deployed to
``~/.hermes/scripts/reports_cred_watchdog.py`` and registered as the
``no_agent`` cron ``a5a36f25bb74`` (``40 5 * * *``, ``deliver=local``).

``~/reports`` is deliberately not a git repo, so no pre-commit/pre-push hook
can ever see it - which is exactly why this watcher exists, and exactly why its
*own* source must live somewhere reviewable. Re-deploy by copying this file
verbatim; ``sha256sum`` of the deployed copy must equal ``sha256sum`` of this
one, otherwise "what is deployed" is unknowable. Keep the two in lockstep:

    cp scripts/security/reports_cred_watchdog.py ~/.hermes/scripts/

The hermetic suite is ``tests/test_reports_cred_watchdog.py`` (pytest) plus the
shell twin ``tests/test_reports_cred_watchdog.sh``.

WHY (card t_4765274f, key-security)
-----------------------------------
Hermes has three credential-literal surfaces: profile state DBs (scrubbed by
`state_db_cred_scan.py`), git repos (pre-push / tree scan), and **~/reports** —
a local-only evidence directory that is not a git repo, so NOTHING gates it.
`~/reports` accumulates CI deploy logs, review patches and handover notes that
quote `.env` blocks, fixture keys and (historically) live passwords. It regrows
by itself every time a worker writes an evidence file, which is exactly the
failure mode a one-shot scrub cannot fix.

CONTRACT (no_agent / deliver=local)
-----------------------------------
* Empty stdout == healthy, per the no_agent silent contract. Nothing is printed
  when the surface is clean AND the policy table is usable.
* A finding prints rule IDS, RELATIVE PATHS, COUNTS and a rule-set provenance
  fingerprint (``ids_sha12``, over the sorted rule-id set - it identifies which
  rule set produced the run without revealing any literal). A literal value is
  NEVER printed, and NO printable value is derived from a literal: reports are
  themselves literal-bearing artefacts and land in the surface this watchdog
  protects (the t_f369348e §5 feedback loop). That is also why a rule with no
  explicit ``id`` is named ``rule-<index>`` - not a prefix AND not even the
  length of its literal, both of which leak something about the secret (a
  truncated literal IS a partial re-plant).
* Always exit 0, on every path including the fail-closed ones. A non-zero exit
  is delivered as a cron FAILURE, which would hide the finding behind a crash
  message. Every input is therefore treated as hostile: files are read as BYTES
  and decoded with ``errors="replace"``, JSON is parsed behind a guard, parsed
  documents are validated by shape before use, a literal that cannot be UTF-8
  encoded makes its rule unusable rather than fatal, and every printed line is
  ASCII-escaped (``_emit``) so that a filename or rule id containing lone
  surrogates cannot raise UnicodeEncodeError on stdout. Nothing this script
  reads or writes can raise its way out of ``main()``.
* FAIL-CLOSED on lost coverage: a watchdog that silently loses part of its
  needle set, or silently skips part of the surface, reports "clean" forever.
  An unusable rule set (wholly or partly), a truncated scan, files skipped for
  size, files that are not regular (never opened, so a FIFO cannot wedge the
  scan), symlinked directories (not descended), paths that cannot be read or
  walked, and an absent scan root are all reported as findings. No file
  extension is skipped: a ``.pyc`` under the root is scanned like any other
  file, because a compiled cache is just as capable of carrying a literal.
  The deadline is enforced per directory AND per file.

ALLOW-LIST (class (a): published e2e/doc fixtures)
--------------------------------------------------
`~/secrets/cred-scan-rules.json` carries rules whose ids say `doc`/`e2e` with
dummy tails (they are marked `"db_scan": false` in the rule set: published on
purpose, excluded from the state-DB scrub but still redacted on the publish /
mirror path). They are echoed verbatim by CI deploy logs and by review patches,
so alerting on them would train the reader to ignore this watchdog. They are
allow-listed by a POLICY TABLE, same shape as the fleet's `cred-exempt.txt`:

    <rule-id-glob> <TAB> <path-glob> <TAB> <owner-card> [<TAB> <why>]

* Paths are matched against the path RELATIVE to the scan root with a tight
  glob->regex translation (see `glob_to_re`): `*` does not cross `/`, `**/`
  spans any number of leading segments. `PurePath.match` is deliberately NOT
  used (its `**` silently fails to span a directory level on 3.13).
* A catch-all path glob (`*`, `**`) is refused: an exemption must be narrow.
* An id-glob that matches no rule in the current rule set is reported as a
  stale policy line and applies to nothing. Both a refused catch-all and a
  stale id-glob are reported even when nothing else is worth printing:
  a policy table that is not doing what its reader thinks is not "healthy",
  and the same is already true of an ordinary finding (it re-reports every
  run until it is fixed). The `why` column is optional; the first three (rule
  id-glob, path glob, owner) are not.
* Deliberately limited to fixtures: everything else alerts. Removing the file
  is safe - no allow-list then exists and every hit alerts.

The allow-list is WATCHDOG-ONLY by design. Do not wire it into `state_sync.py`,
`state_db_cred_scan.py`, `cred_gate.sh` or `scan_all_repos_for_secrets.sh`: the
published fixtures must stay redacted on the publish / mirror path (t_4765274f
§6). This exemption exists so the *alert* stream stays trustworthy, not so the
literals survive the mirror.

BASELINE
--------
Allow-listed hits are still *counted* and diffed against a stored baseline, so
a new file that copies a published fixture (a new CI log, a new patch) is
visible even though it is not an alert. The diff is **per rule id AND per
relative path**, not just per rule: comparing rule totals alone would call a
swap (one allow-listed file deleted while another appears) "unchanged" and stay
silent. Nothing is printed when both the un-allow-listed hits and the
allow-listed totals *and* file set are unchanged.

The baseline is only written from a COMPLETE scan: a deadline-truncated run, a
run carrying any coverage note (unscanned or unreadable paths), or a run whose
stored baseline could not be read never promotes partial counts to the
reference state. It is written atomically (temp file + ``os.replace``), so a
crash mid-write cannot leave the truncated document that the reader has to
tolerate. The stored document is validated strictly and symmetrically on load:
it must be an object; ``allowed``, if the key is present, must map str -> int;
``allowed_files``, if present, must map str -> (str -> int). An explicit
``null`` for either key is not a valid document. Anything that fails is treated
as "no baseline yet" and reported once, rather than crashing the cron on every
subsequent run.

Env overrides (tests): REPORTS_CRED_ROOT, REPORTS_CRED_RULES,
REPORTS_CRED_ALLOWLIST, REPORTS_CRED_BASELINE, REPORTS_CRED_MAX_FILE,
REPORTS_CRED_DEADLINE, REPORTS_CRED_NOW.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
from pathlib import Path

NAME = "reports-cred-watchdog"
DEFAULT_ROOT = "~/reports"
DEFAULT_RULES = "~/secrets/cred-scan-rules.json"
DEFAULT_ALLOWLIST = "~/.hermes/state/reports-cred-allowlist.txt"
DEFAULT_BASELINE = "~/.hermes/state/reports-cred-baseline.json"
MAX_FILE = 64 * 1024 * 1024
DEADLINE = 600.0


def _p(env: str, default: str) -> Path:
    return Path(os.path.expanduser(os.environ.get(env) or default))


def _safe(text) -> str:
    """ASCII-escaped printable form of an arbitrary value.

    Filenames and rule ids can carry lone surrogates (surrogateescape from an
    undecodable filename, or a ``\\udXXX`` escape inside rule-set JSON). Those
    raise UnicodeEncodeError inside print(), which would exit non-zero and
    deliver the finding as a cron FAILURE.
    """
    return (str(text).encode("utf-8", "backslashreplace")
            .decode("ascii", "replace"))


def _emit(line: str) -> None:
    """Print exactly one line, safely, whatever the locale or the bytes."""
    print(_safe(line))


def _num_env(env: str, default):
    """Numeric env override that can never raise and never disables a bound.

    A typo'd override (``REPORTS_CRED_MAX_FILE=64M``) must degrade to the
    default, not abort the scan - an uncaught ValueError here would exit
    non-zero and deliver the finding as a cron failure. ``inf``/``nan`` are
    rejected too: ``REPORTS_CRED_DEADLINE=inf`` would silently switch the
    deadline off.
    """
    raw = os.environ.get(env)
    if not raw:
        return default
    try:
        val = type(default)(raw)
    except (TypeError, ValueError):
        return default
    if isinstance(val, float) and not math.isfinite(val):
        return default
    return val


def _read_text(path: Path) -> str | None:
    """Decode a file defensively, or None when it is not there.

    Invalid UTF-8 must yield a diagnostic, never a UnicodeDecodeError (a
    ValueError) escaping main().
    """
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None


def load_rules(path: Path) -> tuple[list[dict], str, list[str]]:
    """Return (rules, error, warnings).

    rules is [] when the set is unusable; warnings carries per-rule losses that
    do not invalidate the whole set.
    """
    warn: list[str] = []
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return [], f"rule set unreadable ({exc.__class__.__name__})", warn
    try:
        data = json.loads(raw)
    except ValueError:
        return [], "rule set is not valid JSON", warn
    out: list[dict] = []
    entries = data.get("rules", []) if isinstance(data, dict) else []
    if not isinstance(entries, list):
        entries = []
    seen: set[str] = set()
    unusable = 0
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue  # a scalar in the rules array is not a rule, not a crash
        literal = entry.get("literal")
        if not literal:
            continue
        try:
            literal_bytes = str(literal).encode("utf-8")
        except UnicodeEncodeError:
            # JSON tolerates a lone surrogate escape; UTF-8 bytes do not. The
            # literal cannot be searched for, so the rule is UNUSABLE - and
            # that is a coverage loss the operator must hear about, not a
            # traceback and not a silent drop.
            unusable += 1
            continue
        # Fallback id: derived from NEITHER the content NOR the length of the
        # literal (both leak something about the secret; a truncated literal is
        # a partial re-plant, t_f369348e §5). The positional index is unique.
        rid = _safe(entry.get("id") or f"rule-{i}")
        # Duplicate ids would collide in the per-id counting maps and make one
        # rule silently overwrite another's count. Disambiguate deterministically
        # and RECORD the generated id, so a third duplicate cannot re-derive it.
        if rid in seen:
            base_rid, k = rid, 1
            while rid in seen:
                k += 1
                rid = f"{base_rid}-{k}"
        seen.add(rid)
        out.append({"id": rid, "literal_bytes": literal_bytes})
    if unusable:
        warn.append(f"{unusable} rule(s) unusable: literal is not UTF-8 "
                    f"encodable - those literals are NOT being scanned")
    if not out:
        return [], "rule set defines no usable rules", warn
    out.sort(key=lambda r: -len(r["literal_bytes"]))
    return out, "", warn


CATCH_ALL = {"", "*", "**", "/*", "**/*", "/**", "**/**"}


def load_allow(path: Path) -> tuple[list[dict], list[str]]:
    """Return (entries, warnings). entries = {id, glob, owner, re}."""
    entries: list[dict] = []
    warn: list[str] = []
    text = _read_text(path)
    if text is None:
        return entries, warn
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3:
            warn.append(f"allow-list line {i}: needs id-glob<TAB>path-glob<TAB>owner")
            continue
        rid, glob, owner = parts[0], parts[1], parts[2]
        if glob in CATCH_ALL:
            warn.append(f"allow-list line {i}: catch-all path glob refused")
            continue
        entries.append({"id": rid, "glob": glob, "owner": owner,
                        "re": glob_to_re(glob)})
    return entries, warn


def glob_to_re(glob: str) -> "re.Pattern[str]":
    """Translate a path glob into a TIGHT regex.

    `pathlib.PurePath.match` is NOT used: measured on 3.13,
    ``market-pr4-ci/**`` fails to match ``market-pr4-ci/deploylogs/x.log``
    (its `**` is not a recursive segment), so an allow-list written with the
    obvious glob would silently NOT exempt the CI deploy logs - a policy line
    that looks right and does nothing is worse than no line at all.
    `fnmatch` is too loose the other way (`*` crosses `/`, so ``*.diff`` would
    also exempt ``a/b/x.diff``).

    Semantics here (each pinned in the test suite):
      ``**/`` -> zero or more whole path segments   (``(?:[^/]+/)*``)
      ``**``  -> anything, separators included
      ``*``   -> any run of non-`/`, non-newline characters
      ``?``   -> one non-`/`, non-newline character

    Anchored with ``\\Z``, not ``$``: `$` also matches immediately before a
    trailing newline, so ``sub/*.log`` exempted a file literally named
    ``sub/ci.log\\n``. For the same reason the single-character wildcards
    exclude ``\\n``: an allow-list line must never be WIDER than what the
    operator wrote (a narrower one only produces an extra alert; a wider one is
    a silent exemption hole).

    Note ``foo/**/``-style trailing separators: ``**/`` translates to
    ``(?:[^/]+/)*`` so it also matches the empty case (``foo/``), and a
    pattern ending in ``/`` can therefore only match a path ending in ``/``
    (i.e. a directory, which the scanner never yields). Write the pattern
    without the trailing slash.
    """
    out = ["^"]
    i = 0
    while i < len(glob):
        c = glob[i]
        if c == "*":
            if glob[i:i + 3] == "**/":
                out.append("(?:[^/]+/)*")
                i += 3
                continue
            if glob[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/\n]*")
        elif c == "?":
            out.append("[^/\n]")
        else:
            out.append(re.escape(c))
        i += 1
    out.append("\\Z")
    return re.compile("".join(out))


def scan(root: Path, rules: list[dict], allow):
    """Walk root.

    Return (allowed_by_rule, allowed_by_file, unallowed, truncated, errors):
      allowed_by_rule : {rule id: total occurrences still counted, not alerted}
      allowed_by_file : {rel path: {rule id: occurrences}} for allowed hits
      unallowed       : {rule id: {rel path: occurrences}}
    """
    allowed_by_rule: dict[str, int] = {}
    allowed_by_file: dict[str, dict[str, int]] = {}
    unallowed: dict[str, dict[str, int]] = {}
    errors: list[str] = []
    started = time.monotonic()
    deadline = _num_env("REPORTS_CRED_DEADLINE", DEADLINE)
    max_file = _num_env("REPORTS_CRED_MAX_FILE", MAX_FILE)
    seen = 0
    oversize = 0
    unreadable = 0
    nonregular = 0
    linked = 0

    def onerror(_exc) -> None:
        """os.walk swallows unlistable directories by default: count them."""
        nonlocal unreadable
        unreadable += 1

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False,
                                                onerror=onerror):
        # Checked per directory as well as per file: a tree of empty
        # directories costs nothing to walk but must still be bounded.
        if time.monotonic() - started > deadline:
            errors.append(f"deadline reached after {seen} files")
            return allowed_by_rule, allowed_by_file, unallowed, True, errors
        # followlinks=False means a symlinked directory is not descended: that
        # is a deliberate anti-loop choice, but a silent one is a coverage
        # hole, so count it.
        linked += sum(1 for d in dirnames
                      if os.path.islink(os.path.join(dirpath, d)))
        dirnames.sort()
        for fn in sorted(filenames):
            if time.monotonic() - started > deadline:
                errors.append(f"deadline reached after {seen} files")
                return allowed_by_rule, allowed_by_file, unallowed, True, errors
            p = os.path.join(dirpath, fn)
            seen += 1
            try:
                st = os.stat(p)
            except OSError:
                unreadable += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                # Never open a FIFO/device/socket: a FIFO with no writer blocks
                # the read forever and the deadline is only checked per file.
                nonregular += 1
                continue
            if st.st_size > max_file:
                oversize += 1
                continue
            try:
                with open(p, "rb") as fh:
                    data = fh.read()
            except OSError:
                unreadable += 1
                continue
            rel = os.path.relpath(p, str(root))
            hits: dict[str, int] = {}
            for r in rules:
                n = data.count(r["literal_bytes"])
                if n:
                    hits[r["id"]] = hits.get(r["id"], 0) + n
            if not hits:
                continue
            for rid, n in hits.items():
                if any(fnmatch.fnmatch(rid, e["id"]) and e["re"].match(rel)
                       for e in allow):
                    allowed_by_rule[rid] = allowed_by_rule.get(rid, 0) + n
                    allowed_by_file.setdefault(rel, {})[rid] = n
                else:
                    unallowed.setdefault(rid, {})[rel] = n
    # Fail-closed: a literal inside a file this run could not read, or inside
    # an oversized, non-regular or symlinked-away file, must NOT read as
    # "clean" - it is reported as UNSCANNED.
    if oversize:
        errors.append(f"{oversize} file(s) over REPORTS_CRED_MAX_FILE "
                      f"({max_file} B) were not scanned")
    if nonregular:
        errors.append(f"{nonregular} non-regular file(s) (fifo/device/socket) "
                      f"were not scanned")
    if linked:
        errors.append(f"{linked} symlinked dir(s) were not descended")
    if unreadable:
        errors.append(f"{unreadable} path(s) could not be read or walked")
    return allowed_by_rule, allowed_by_file, unallowed, False, errors


def _file_totals(by_file: dict) -> dict[str, int]:
    return {rel: sum(v.values()) for rel, v in (by_file or {}).items()}


def _is_count(v) -> bool:
    """A stored count is a real int: `True` is an int, and is not a count."""
    return isinstance(v, int) and not isinstance(v, bool)


def _load_baseline(path: Path) -> tuple[dict, dict, str]:
    """Return (allowed_by_rule, allowed_by_file, state).

    state is "ok", "absent" (no baseline recorded yet - expected on the very
    first run, and not worth a report on a clean surface) or "invalid" (the
    file is there but is not a baseline document of the expected shape).

    Validation is STRICT and symmetric: the top level must be an object;
    ``allowed``, if the key is PRESENT, must map str -> int (an explicit
    ``null`` is not a mapping); ``allowed_files``, if present, must map
    str -> (str -> int). Anything else - including a valid-JSON but wrong-typed
    document, and including invalid UTF-8 - is "invalid", returned with empty
    maps. A baseline must never raise out of main(), where it would exit
    non-zero and turn every subsequent run into a cron FAILURE that hides the
    finding; and it is reported exactly once, because the next complete run
    rewrites it.
    """
    text = _read_text(path)
    if text is None:
        return {}, {}, "absent"
    try:
        loaded = json.loads(text)
    except ValueError:
        return {}, {}, "invalid"
    if not isinstance(loaded, dict):
        return {}, {}, "invalid"
    allowed: dict[str, int] = {}
    if "allowed" in loaded:
        raw_allowed = loaded["allowed"]
        if not isinstance(raw_allowed, dict):
            return {}, {}, "invalid"
        for k, v in raw_allowed.items():
            if not isinstance(k, str) or not _is_count(v):
                return {}, {}, "invalid"
            allowed[k] = v
    files: dict[str, dict[str, int]] = {}
    if "allowed_files" in loaded:
        raw_files = loaded["allowed_files"]
        if not isinstance(raw_files, dict):
            return {}, {}, "invalid"
        for k, v in raw_files.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                return {}, {}, "invalid"
            inner: dict[str, int] = {}
            for rid, n in v.items():
                if not isinstance(rid, str) or not _is_count(n):
                    return {}, {}, "invalid"
                inner[rid] = n
            files[k] = inner
    return allowed, files, "ok"


def main() -> int:
    root = _p("REPORTS_CRED_ROOT", DEFAULT_ROOT)
    rules_path = _p("REPORTS_CRED_RULES", DEFAULT_RULES)
    allow_path = _p("REPORTS_CRED_ALLOWLIST", DEFAULT_ALLOWLIST)
    base_path = _p("REPORTS_CRED_BASELINE", DEFAULT_BASELINE)
    now = os.environ.get("REPORTS_CRED_NOW") or time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    if not root.is_dir():
        # Not silent: a missing/unmounted root means NOTHING is being watched,
        # which is the exact "reports clean forever" failure this card closes.
        _emit(f"{NAME}: coverage LOST - scan root {root} is not a directory, "
              f"so no credential literal on the ~/reports surface is being "
              f"watched")
        return 0
    rules, err, warn = load_rules(rules_path)
    if err:
        _emit(f"{NAME}: RULE SET USABLE? NO - {err} ({rules_path})")
        _emit("  coverage LOST on the ~/reports surface: the watchdog cannot "
              "see any literal until the rule set is restored")
        return 0
    allow, allow_warn = load_allow(allow_path)
    warn.extend(allow_warn)
    rule_ids = {r["id"] for r in rules}
    for e in allow:
        if not any(fnmatch.fnmatch(rid, e["id"]) for rid in rule_ids):
            warn.append(f"allow-list id-glob {e['id']!r} matches no rule in the "
                        f"current set (stale, applies to nothing)")

    allowed, allowed_files, unallowed, truncated, errors = scan(
        root, rules, allow)

    base_allowed, base_files, base_state = _load_baseline(base_path)
    if base_state == "invalid":
        warn.append(f"baseline {base_path} is not a usable baseline document - "
                    f"treating the whole surface as changed")

    changed_rules = sorted(k for k in set(allowed) | set(base_allowed)
                           if allowed.get(k) != base_allowed.get(k))
    now_files, was_files = _file_totals(allowed_files), _file_totals(base_files)
    changed_files = sorted(k for k in set(now_files) | set(was_files)
                           if now_files.get(k) != was_files.get(k))

    # A warning is part of the report: a policy table that is not doing what its
    # reader thinks must not be swallowed just because nothing else printed.
    findings = bool(unallowed) or truncated or errors or bool(warn)
    if not findings and not changed_rules and not changed_files:
        return 0

    rules_sha = hashlib.sha256(json.dumps(sorted(rule_ids)).encode()).hexdigest()[:12]
    _emit(f"{NAME}: ~/reports credential-literal report (scan {now})")
    _emit(f"  root={root} rule_set={rules_path} rules={len(rules)} "
          f"ids_sha12={rules_sha}")
    _emit(f"  allow_list={allow_path} entries={len(allow)}")
    if truncated or errors:
        _emit(f"  INCOMPLETE SCAN (fail-closed): {len(errors)} stop reason(s)")
        for e in errors:
            _emit(f"    - {e}")
    if unallowed:
        tot = sum(sum(v.values()) for v in unallowed.values())
        _emit(f"  UN-ALLOW-LISTED: {tot} occurrence(s) in "
              f"{sum(len(v) for v in unallowed.values())} file(s) - scrub or "
              f"allow-list with a narrow path glob")
        for rid in sorted(unallowed):
            for rel, n in sorted(unallowed[rid].items()):
                _emit(f"    RULE {rid}  {rel}  n={n}")
    if changed_rules or changed_files:
        _emit(f"  ALLOW-LISTED (published fixture, not an alert) changed vs "
              f"baseline for {len(changed_rules)} rule(s) / "
              f"{len(changed_files)} file(s):")
        for rid in changed_rules:
            _emit(f"    RULE {rid}: now={allowed.get(rid, 0)} "
                  f"baseline={base_allowed.get(rid, 0)}")
        for rel in changed_files:
            _emit(f"    FILE {rel}: now={now_files.get(rel, 0)} "
                  f"baseline={was_files.get(rel, 0)}")
    for w in warn:
        _emit(f"  WARN {w}")
    _emit("  action: identify the rule id, then either scrub the artefact in "
          "place (replacement marker) or add a one-rule/one-path line to "
          f"{allow_path} with an owner card")

    if truncated or errors:
        # Never promote partial or incomplete counts to the reference state:
        # a truncated or partial scan would bake an undercount in as the new
        # "normal".
        _emit("  WARN baseline NOT updated: the scan was incomplete")
        return 0
    try:
        base_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"updated": now, "allowed": allowed, "allowed_files": allowed_files,
             "rules": len(rules),
             "files_with_hits": len(allowed_files) + sum(
                 len(v) for v in unallowed.values()),
             "unallowed_occurrences":
                 sum(sum(v.values()) for v in unallowed.values())},
            indent=1, sort_keys=True)
        # Atomic: a crash mid-write must not leave the truncated document that
        # the reader would then have to tolerate on every later run.
        tmp = base_path.parent / (base_path.name + ".tmp")
        tmp.write_text(payload)
        os.replace(tmp, base_path)
    except OSError as exc:
        _emit(f"  WARN could not update baseline {base_path}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
